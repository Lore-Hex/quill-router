"""Run a real deploy script to completion without touching anything real.

WHY THIS EXISTS
---------------
The question "does this bring-up script actually run the completeness gate?"
was answered, for one commit, by a regex: does the string
``verify_cloud_complete.sh <cloud>`` appear in the script's last N lines? Three
reviewers killed it for the same reason, and it is the reason this whole change
exists: that predicate is satisfied by a heredoc body, by a printed
instruction, and by a commented-out line. Printing the step is not doing the
step. No amount of hardening the regex fixes a proof-by-text — the next
careless edit wins, and the check goes on reporting success.

So the script is EXECUTED, and two properties are asserted about what it did:

  1. the gate was CALLED, with this cloud;
  2. when the gate FAILS, the script exits non-zero.

A printed instruction fails both by construction. So does a commented-out call,
a heredoc, and a call whose exit status is swallowed.

HOW ISOLATED IT IS, EXACTLY
---------------------------
Stated precisely rather than flatteringly, because "hermetic" was claimed here
before and overstated three separate things.

``PATH`` is one directory, built here, containing:

* a recording stub for each name in :data:`STUBBED_COMMANDS` — the commands
  these scripts use to leave the machine or change something outside it
  (``aws``, ``az``, ``gcloud``, ``docker``, ``curl``, ``ssh``, ``systemctl``,
  ``journalctl``, ``clickhouse-client``, ``sleep``, ...). Each writes its argv
  to a shared ordered log and exits 0;
* a symlink to **every other entry of /bin and /usr/bin**, plus ``jq`` from the
  invoking ``PATH`` on macOS where it is not installed in either directory.
  This is not a curated reimplementation of text utilities: the real local
  executables remain available to the script.

So the isolation is *by name*, and its boundary is :data:`STUBBED_COMMANDS`. A
script that reached the network through some tool nobody listed — ``ftp``,
``telnet``, a language runtime — would reach it. What the harness does
guarantee is what the two assertions need: the scripts under test call the
cloud CLIs and ``curl``, all of which are stubs, and the ``bash`` they run is
this machine's.

``$HOME`` and ``$TMPDIR`` point inside the temp directory, and the repository
the scripts see is a COPY of ``clickhouse/``, ``src/`` and ``scripts/``: they
read the SQL schemas and the package for real, and writes land in the copy
rather than in the checkout the suite is running from. That is a copy, not a
sandbox — an absolute path would still escape it — but no script here uses one.
``verify_cloud_complete.sh`` in that copy is replaced by a stub that records the
call and exits with ``HARNESS_VERIFIER_RC``; ``cloud_complete_gate.sh`` is the
real one, because its behaviour is part of what is being proven, and it resolves
its verifier relative to itself, which is how the stub gets found.

The copy is not a git repository, and ``GIT_CEILING_DIRECTORIES`` is set to
the harness root so git's upward repository discovery stops there. That
boundary is load-bearing: ``cloud_bake_gate.sh`` runs ``git -C "$repo_root"
fetch --quiet origin main`` (and ``mirror_repo_to_gcs.sh`` reads ``origin``'s
URL the same way), and a basetemp INSIDE a checkout -- ``pytest
--basetemp=.pytest-tmp`` from the repo root -- once let that discovery climb
out of the copy into the developer's real repository and fetch from its
origin. Over SSH that spawned the stub ``ssh``, which does not speak the git
protocol, so git and the stub deadlocked until the subprocess timeout and were
left orphaned; over HTTPS git uses libcurl rather than the stub ``curl``, so it
would have been a real network fetch from inside a unit test. With the ceiling
the scripts see exactly what a system-temp basetemp shows them: ``not a git
repository`` and the documented ``git fetch origin main failed`` branch. A test
that needs a repository ``git init``s the copy itself
(``_initialize_bake_harness_repo``); the ceiling never excludes the directory
git starts from, only its parents.

WHAT THE STUB RESPONSES ARE, AND WHAT THEY ARE NOT
--------------------------------------------------
Some scripts check their own work — ``aws_eu_control_plane.sh`` refuses to
continue unless App Runner reports it is serving the digest that was just
pushed. A stub that answers ``stub-output`` to everything fails that check, and
correctly. :data:`SCRIPT_FIXTURES` therefore gives a few argv patterns a
plausible answer, so the script can reach its own end.

That is a fixture, and it is worth being precise about what it can and cannot
launder: the two properties above are about the script's CONTROL FLOW at the
gate, and no answer a stub gives can make a swallowed exit status non-zero or
conjure a call that is not there. What a wrong fixture does is stop the script
early — a loud failure in this harness, never a false pass. A script whose
middle cannot be answered without asserting the answer it wants is recorded as
NOT_PROVEN instead; ``aws_eu_clickhouse_drain_install.sh`` is that script.
"""

from __future__ import annotations

import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

from scripts.deploy import service_surface_url_map as URL_MAP

REPO_ROOT = Path(__file__).resolve().parents[1]
# Unrelated operator tests exercise the pre-terminal-override surface topology.
# Routing tests opt into each state explicitly, never via the committed switch.
BASELINE_TERMINAL_ROUTE_ENABLED = False

#: Commands replaced by a recording stub: anything that reaches the network, a
#: cloud API, another host, or this machine's state. ``sleep`` is here so a
#: script's waiter loops do not make the suite take twenty minutes.
STUBBED_COMMANDS: tuple[str, ...] = (
    "aws",
    "az",
    "gcloud",
    "gc",
    "gsutil",
    "bq",
    "docker",
    "podman",
    "curl",
    "wget",
    "ssh",
    "scp",
    "rsync",
    "systemctl",
    "journalctl",
    "clickhouse-client",
    "psql",
    "openssl",
    "apt-get",
    "useradd",
    "terraform",
    "gh",
    "kubectl",
    "helm",
    "uv",
    "sudo",
    "nc",
    "ping",
    "dig",
    "host",
    "sleep",
)

#: Directories whose real contents the scripts read (SQL schemas, the package
#: they tar up). Copied rather than symlinked so nothing a script does can
#: reach the checkout the test suite is running from.
MIRRORED = ("clickhouse", "src", "scripts", "infra")

#: ~10MB of web assets no deploy script reads; the drain installer excludes the
#: same three by name when it builds its payload.
_IGNORED = shutil.ignore_patterns(
    "__pycache__", "static", "templates", "content", ".git", "*.pyc", "node_modules"
)

_STUB = r"""#!/usr/bin/env bash
# Recording stub. Writes one tab-separated line per invocation to the shared
# ordered log, answers from the fixture table if anything matches, and exits 0.
record="${0##*/}"
for a in "$@"; do
    recorded="${a//$'\n'/\\n}"
    recorded="${recorded//$'\t'/\\t}"
    printf -v record '%s\t%s' "$record" "$recorded"
done
# A Cloud Run argv exceeds stdio's buffer. Even one printf can interleave
# several writes with another region, so serialize complete log records.
python3 - "$HARNESS_ARGV_LOG" "$record" <<'PY' || exit 1
import fcntl
import sys

with open(sys.argv[1], "a", encoding="utf-8") as log:
    fcntl.flock(log, fcntl.LOCK_EX)
    log.write(sys.argv[2] + "\n")
    log.flush()
PY
# Drain stdin before answering. A stub that exits without reading closes the
# pipe under its upstream, and `aws ecr get-login-password | docker login
# --password-stdin` then dies of SIGPIPE -- 141 through `set -o pipefail`, in
# about one run in eighty. That is the harness inventing a failure in the
# script it is measuring, which would be a flake in the one suite that must not
# have any. The run's stdin is /dev/null, so this returns immediately when the
# stub is not in a pipeline.
cat >/dev/null 2>&1 || true
joined="${0##*/} $*"

# The operator-run AWS and Azure control-plane scripts share the real
# generation-fenced GCS mutex. Model that one object instead of letting the
# generic success fallback invent an invalid generation or unreadable record.
if [ "${0##*/}" = "gcloud" ] && [ "$1 $2 $3" = "storage buckets describe" ]; then
  printf '{"name":"tr-deploy-mutex-quill-cloud-proxy","lifecycle_config":{"rule":[]}}\n'
  exit 0
fi
if [ "${0##*/}" = "gcloud" ] \
    && [[ " $* " == *"trusted-router-production.json"* ]]; then
  case "$1 $2 $3" in
    "storage cp "*)
      source_path="$3"
      destination_path="$4"
      if [[ "$destination_path" == gs://* ]]; then
        generation=0
        [ ! -f "${HARNESS_DEPLOY_MUTEX_STATE}.generation" ] || generation="$(cat "${HARNESS_DEPLOY_MUTEX_STATE}.generation")"
        [[ " $* " == *" --if-generation-match=${generation}"* ]] || { echo '412 precondition failed' >&2; exit 1; }
        cp "$source_path" "$HARNESS_DEPLOY_MUTEX_STATE"
        printf '%s\n' "$((generation + 1))" > "${HARNESS_DEPLOY_MUTEX_STATE}.generation"
      else
        [ -f "$HARNESS_DEPLOY_MUTEX_STATE" ] || exit 1
        cp "$HARNESS_DEPLOY_MUTEX_STATE" "$destination_path"
      fi
      exit 0
      ;;
    "storage objects describe")
      [ -f "$HARNESS_DEPLOY_MUTEX_STATE" ] || { echo '404 not found' >&2; exit 1; }
      cat "${HARNESS_DEPLOY_MUTEX_STATE}.generation"
      exit 0
      ;;
    "storage rm "*)
      [ -f "$HARNESS_DEPLOY_MUTEX_STATE" ] || exit 1
      rm -f "$HARNESS_DEPLOY_MUTEX_STATE"
      exit 0
      ;;
  esac
fi

# Some execution tests need the real bake gate to pass so they can exercise
# the artifact checks immediately after it. Feed every discovery CLI the same
# old, merged commit from the isolated harness repository.
if [ -n "${HARNESS_CLOUD_BAKE_SHA:-}" ]; then
  case "${0##*/}:$1:$2" in
    gcloud:run:services)
      printf '%s\n' \
        '{"status":{"traffic":[{"revisionName":"harness-serving","percent":100}]}}'
      exit 0
      ;;
    gcloud:run:revisions)
      printf 'harness.invalid/trusted-router:%s\n' "$HARNESS_CLOUD_BAKE_SHA"
      exit 0
      ;;
    az:containerapp:revision)
      printf '[{"name":"harness-serving","properties":{"createdTime":"2026-01-01T00:00:00Z","trafficWeight":100,"healthState":"Healthy","template":{"containers":[{"image":"harness.invalid/trusted-router@sha256:%064d","env":[{"name":"TR_RELEASE","value":"%s"}]}]}}}]\n' \
        0 "$HARNESS_CLOUD_BAKE_SHA"
      exit 0
      ;;
    aws:apprunner:list-services)
      printf '%s\n' 'arn:aws:apprunner:eu-west-3:123456789012:service/tr-eu/harness'
      exit 0
      ;;
    aws:apprunner:list-operations)
      printf '%s\n' 'SUCCEEDED'
      exit 0
      ;;
    aws:apprunner:describe-service)
      if [[ " $* " == *"Service.Status"* ]]; then
        printf '%s\n' 'RUNNING'
      elif [[ " $* " == *"ImageIdentifier"* ]]; then
        printf 'harness.invalid/trusted-router@sha256:%064d\n' 0
      else
        printf '%s\n' "$HARNESS_CLOUD_BAKE_SHA"
      fi
      exit 0
      ;;
    curl:--fail:--silent)
      printf '%s\n' '{"data":{"overall_status":"up"}}'
      exit 0
      ;;
  esac
fi

# Some deploy tests need to inspect the exact cloud-init document handed to
# Azure. Capture the file at the command boundary, before the script's EXIT
# trap removes its temporary copy.
if [ "${0##*/}" = "az" ] && [ -n "${HARNESS_CAPTURE_CUSTOM_DATA:-}" ]; then
  previous=""
  for argument in "$@"; do
    if [ "$previous" = "custom-data" ]; then
      cp "$argument" "$HARNESS_CAPTURE_CUSTOM_DATA"
      break
    fi
    [ "$argument" = "--custom-data" ] && previous="custom-data" || previous=""
  done
fi

if [ "${0##*/}" = "aws" ] && [ -n "${HARNESS_CAPTURE_SSM_PARAMETERS:-}" ]; then
  previous=""
  for argument in "$@"; do
    if [ "$previous" = "parameters" ]; then
      cp "${argument#file://}" "$HARNESS_CAPTURE_SSM_PARAMETERS"
      break
    fi
    [ "$argument" = "--parameters" ] && previous="parameters" || previous=""
  done
fi

if { [ "${0##*/}" = "gcloud" ] || [ "${0##*/}" = "gc" ]; } \
    && [[ " $* " == *" run services describe "* ]] \
    && [[ " $* " == *"status.traffic[?tag="* ]]; then
  printf '%s\n' \
    'HARNESS ERROR: gcloud does not support JMESPath filters in resource projections' >&2
  exit 64
fi

# Model per-region Cloud Run traffic for the secondary-ramp execution tests.
# The initial table is parsed by DeployScriptHarness.run into a mutable JSON
# state file; update-traffic changes that state so the script's post-ramp
# resolver sees the exact split created by its preceding call.
if [ -n "${HARNESS_CLOUD_RUN_TRAFFIC:-}" ] \
    && [ "${0##*/}" = "gcloud" ] \
    && [[ " $* " == *" run revisions describe "* ]] \
    && [[ " $* " == *" --format=json "* ]]; then
  printf '{"metadata":{"annotations":{"autoscaling.knative.dev/minScale":"%s"}},"status":{"conditions":[{"type":"Ready","status":"True"}]}}\n' "${HARNESS_CLOUD_RUN_REVISION_MIN:-2}"
  exit 0
fi
if [ -n "${HARNESS_CLOUD_RUN_TRAFFIC:-}" ] \
    && [ "${0##*/}" = "gcloud" ] \
    && [[ " $* " == *" run services "*" trusted-router "* ]]; then
  region=""
  previous=""
  for argument in "$@"; do
    case "$argument" in
      --region=*) region="${argument#--region=}" ;;
      --region) previous="region"; continue ;;
    esac
    if [ "$previous" = "region" ]; then
      region="$argument"
    fi
    previous=""
  done
  if [[ " $* " == *" run services update-traffic trusted-router "* ]] \
      && [[ " $* " == *" --update-tags="* ]]; then
    tag_assignment=""
    for argument in "$@"; do
      case "$argument" in --update-tags=*) tag_assignment="${argument#--update-tags=}" ;; esac
    done
    printf '%s\n' "${tag_assignment#*=}" >"${HARNESS_PROBE_TAG_STATE_DIR}/${region}.${tag_assignment%%=*}"
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router "* ]] \
      && [[ " $* " == *" --remove-tags="* ]]; then
    for argument in "$@"; do
      case "$argument" in --remove-tags=*) rm -f "${HARNESS_PROBE_TAG_STATE_DIR}/${region}.${argument#--remove-tags=}" ;; esac
    done
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router "* ]] \
      && [[ " $* " == *" --to-revisions="* ]]; then
    assignments=""
    for argument in "$@"; do
      case "$argument" in --to-revisions=*) assignments="${argument#--to-revisions=}" ;; esac
    done
    python3 - "$HARNESS_CLOUD_RUN_TRAFFIC_STATE" "$region" "$assignments" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
state = json.loads(path.read_text())
traffic = []
for assignment in sys.argv[3].split(","):
    revision, percent = assignment.rsplit("=", 1)
    traffic.append({"revisionName": revision, "percent": int(percent)})
state[sys.argv[2]] = traffic
path.write_text(json.dumps(state, sort_keys=True) + "\n")
PY
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    python3 - "$HARNESS_CLOUD_RUN_TRAFFIC_STATE" \
        "$HARNESS_PROBE_TAG_STATE_DIR" "$region" <<'PY'
import json
import pathlib
import sys

state = json.loads(pathlib.Path(sys.argv[1]).read_text())
traffic = list(state.get(sys.argv[3], []))
for tag in ("staged-probe", "staged-drain"):
    tag_path = pathlib.Path(sys.argv[2]) / f"{sys.argv[3]}.{tag}"
    if tag_path.is_file():
        traffic.append(
            {"revisionName": tag_path.read_text().strip(), "percent": 0, "tag": tag}
        )
print(json.dumps({
    "metadata": {"generation": 1, "annotations": {
        "run.googleapis.com/ingress": "internal-and-cloud-load-balancing"
    }},
    "status": {
        "observedGeneration": 1,
        "conditions": [{"type": "Ready", "status": "True"}],
        "traffic": traffic,
    },
}, separators=(",", ":")))
PY
    exit 0
  fi
fi

if [ "${HARNESS_PUBLIC_SURFACE_SMOKE:-0}" = "1" ]; then
  region=""
  previous=""
  output_file=""
  ingress=""
  for argument in "$@"; do
    case "$argument" in
      --region=*) region="${argument#--region=}" ;;
      --region) previous="region"; continue ;;
      --ingress=*) ingress="${argument#--ingress=}" ;;
      --ingress) previous="ingress"; continue ;;
      -o) previous="output"; continue ;;
    esac
    case "$previous" in
      region) region="$argument" ;;
      ingress) ingress="$argument" ;;
      output) output_file="$argument" ;;
    esac
    previous=""
  done
  if [[ " $* " == *" run deploy trusted-router-public "* ]] \
      && [[ " $* " == *"status.latestCreatedRevisionName"* ]]; then
    # HARNESS_PUBLIC_DEPLOY_IGNORES_INGRESS models ingress drift: the deploy
    # succeeds but the service keeps whatever ingress it had.
    [ "${HARNESS_PUBLIC_DEPLOY_IGNORES_INGRESS:-0}" = "1" ] || \
    python3 - "$HARNESS_PUBLIC_INGRESS_STATE" "$region" "$ingress" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
state = json.loads(path.read_text())
state[sys.argv[2]] = sys.argv[3]
path.write_text(json.dumps(state, sort_keys=True) + "\n")
PY
    printf 'trusted-router-public-candidate-%s\n' "$region"
    exit 0
  fi
  if [[ " $* " == *" run services update trusted-router-public "* ]] \
      && [ -n "$ingress" ]; then
    python3 - "$HARNESS_PUBLIC_INGRESS_STATE" "$region" "$ingress" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
state = json.loads(path.read_text())
state[sys.argv[2]] = sys.argv[3]
path.write_text(json.dumps(state, sort_keys=True) + "\n")
PY
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *" --update-tags="* ]]; then
    tag_assignment=""
    for argument in "$@"; do
      case "$argument" in --update-tags=*) tag_assignment="${argument#--update-tags=}" ;; esac
    done
    printf '%s\n' "${tag_assignment#*=}" >"${HARNESS_PROBE_TAG_STATE_DIR}/${region}"
    if [ "${HARNESS_PUBLIC_TERM_DURING_PROBE_TAG_REGION:-}" = "$region" ]; then
      kill -TERM "$PPID"
      exit 143
    fi
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *" --remove-tags="* ]]; then
    remaining="$(cat "$HARNESS_PROBE_TAG_REMOVE_FAILURES_STATE")"
    if [ "${HARNESS_PROBE_TAG_REMOVE_ALWAYS_FAIL:-0}" = "1" ] || [ "$remaining" -gt 0 ]; then
      if [ "$remaining" -gt 0 ]; then
        printf '%s\n' "$((remaining - 1))" >"$HARNESS_PROBE_TAG_REMOVE_FAILURES_STATE"
      fi
      exit 1
    fi
    rm -f "${HARNESS_PROBE_TAG_STATE_DIR}/${region}"
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *"--to-revisions=trusted-router-public-candidate-${region}=100"* ]] \
      && [ "${HARNESS_PUBLIC_TERM_DURING_PROMOTE_REGION:-}" = "$region" ]; then
    kill -TERM "$PPID"
    exit 143
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *"--to-revisions=trusted-router-public-active=100"* ]] \
      && [ "${HARNESS_PUBLIC_RESTORE_FAIL_REGION:-}" = "$region" ]; then
    exit 1
  fi
  # HARNESS_PUBLIC_RESTORE_NOOP_REGION: a restore that reports success but
  # leaves the candidate serving, which only a read-back can catch.
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *"--to-revisions=trusted-router-public-active=100"* ]] \
      && [ "${HARNESS_PUBLIC_RESTORE_NOOP_REGION:-}" = "$region" ]; then
    exit 0
  fi
  # Which revision each region serves, read by service describe and the load
  # balancer model below.
  if [[ " $* " == *" run services update-traffic trusted-router-public "* ]] \
      && [[ " $* " == *" --to-revisions="* ]]; then
    assignment=""
    for argument in "$@"; do
      case "$argument" in --to-revisions=*) assignment="${argument#--to-revisions=}" ;; esac
    done
    printf '%s\n' "${assignment%=*}" >"${HARNESS_PUBLIC_SERVING_DIR}/${region}"
    exit 0
  fi
  # The pre-traffic gate reads the candidate's Ready and capacity conditions.
  if [[ " $* " == *" run revisions describe trusted-router-public-candidate-"* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    pending="$(cat "$HARNESS_PUBLIC_CANDIDATE_PENDING_STATE")"
    if [ "$pending" -gt 0 ]; then
      printf '%s\n' "$((pending - 1))" >"$HARNESS_PUBLIC_CANDIDATE_PENDING_STATE"
    fi
    if [ "${HARNESS_PUBLIC_CANDIDATE_NOT_READY_REGION:-}" = "$region" ] \
        || [ "$pending" -gt 0 ]; then
      printf '{"metadata":{"name":"trusted-router-public-candidate-%s"},"status":{"conditions":[{"type":"Ready","status":"False"}],"desiredReplicas":0}}\n' "$region"
    else
      printf '{"metadata":{"name":"trusted-router-public-candidate-%s"},"status":{"conditions":[{"type":"Ready","status":"True"},{"type":"MinInstancesProvisioned","status":"True"}],"desiredReplicas":%s}}\n' \
        "$region" "${TR_PUBLIC_MIN_INSTANCES:-2}"
    fi
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router-public "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    python3 - "$HARNESS_PUBLIC_INGRESS_STATE" "$HARNESS_PROBE_TAG_STATE_DIR" "$region" \
        "$HARNESS_PUBLIC_SERVING_DIR" <<'PY'
import json
import pathlib
import sys

tag_path = pathlib.Path(sys.argv[2]) / sys.argv[3]
region = sys.argv[3]
ingress = json.loads(pathlib.Path(sys.argv[1]).read_text())[region]
# The revision this region actually serves: what the last effective traffic
# update set, else the revision the run started with.
serving_path = pathlib.Path(sys.argv[4]) / region
serving = (
    serving_path.read_text().strip() if serving_path.is_file()
    else "trusted-router-public-active"
)
traffic = [
    {
        "percent": 100,
        "revisionName": serving,
    }
]
if tag_path.is_file():
    traffic.append(
        {
            "percent": 0,
            "revisionName": tag_path.read_text().strip(),
            "tag": "public-revision-probe",
        }
    )
print(
    json.dumps(
        {
            "metadata": {
                "annotations": {"run.googleapis.com/ingress": ingress}
            },
            "status": {"traffic": traffic},
        },
        separators=(",", ":"),
    )
)
PY
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router "* ]] \
      && [[ " $* " == *" --update-tags="* ]]; then
    tag_assignment=""
    for argument in "$@"; do
      case "$argument" in --update-tags=*) tag_assignment="${argument#--update-tags=}" ;; esac
    done
    printf '%s\n' "${tag_assignment#*=}" >"${HARNESS_PROBE_TAG_STATE_DIR}/${region}"
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router "* ]] \
      && [[ " $* " == *" --remove-tags="* ]]; then
    rm -f "${HARNESS_PROBE_TAG_STATE_DIR}/${region}"
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    # The combined service's ingress in this region: what the last deploy
    # wrote (recorded below the failure table), else the run's initial value.
    service_ingress="${HARNESS_ROLLOUT_INITIAL_INGRESS:-internal-and-cloud-load-balancing}"
    if [ -n "${HARNESS_ROLLOUT_INGRESS_DIR:-}" ] \
        && [ -f "${HARNESS_ROLLOUT_INGRESS_DIR}/${region}.readback-failures" ]; then
      remaining="$(cat "${HARNESS_ROLLOUT_INGRESS_DIR}/${region}.readback-failures")"
      if [ "$remaining" -gt 0 ]; then
        printf '%s\n' "$((remaining - 1))" \
          >"${HARNESS_ROLLOUT_INGRESS_DIR}/${region}.readback-failures"
        echo "ERROR: (gcloud.run.services.describe) harness read failure" >&2
        exit 1
      fi
    fi
    if [ -n "${HARNESS_ROLLOUT_INGRESS_DIR:-}" ] \
        && [ -f "${HARNESS_ROLLOUT_INGRESS_DIR}/${region}" ]; then
      service_ingress="$(cat "${HARNESS_ROLLOUT_INGRESS_DIR}/${region}")"
    fi
    python3 - "$HARNESS_PROBE_TAG_STATE_DIR" "$region" "$service_ingress" <<'PY'
import json
import pathlib
import sys

tag_path = pathlib.Path(sys.argv[1]) / sys.argv[2]
ingress = sys.argv[3]
traffic = [{"percent": 100, "revisionName": "trusted-router-active"}]
if tag_path.is_file():
    traffic.append(
        {
            "percent": 0,
            "revisionName": tag_path.read_text().strip(),
            "tag": "staged-probe",
        }
    )
print(json.dumps({
    "metadata": {"generation": 1, "annotations": {
        "run.googleapis.com/ingress": ingress
    }},
    "status": {
        "observedGeneration": 1,
        "conditions": [{"type": "Ready", "status": "True"}],
        "traffic": traffic,
    },
}, separators=(",", ":")))
PY
    exit 0
  fi
  if [[ " $* " == *" run revisions describe trusted-router-candidate "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    if [ "${HARNESS_ROLLOUT_CANDIDATE_READY:-1}" = "1" ]; then
      printf '%s\n' '{"metadata":{"name":"trusted-router-candidate"},"status":{"conditions":[{"type":"Ready","status":"True"},{"type":"MinInstancesProvisioned","status":"True"}],"desiredReplicas":2}}'
    else
      printf '%s\n' '{"metadata":{"name":"trusted-router-candidate"},"status":{"conditions":[{"type":"Ready","status":"False"}],"desiredReplicas":0}}'
    fi
    exit 0
  fi
  if [[ " $* " == *" run revisions describe trusted-router-public-active "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    # A revision is immutable: its client-IP mode is fixed when the run starts
    # and does not follow later changes to the service's ingress.
    python3 - <<'PY'
import json
import os
env = [{"name": "TR_RATE_LIMIT_CLIENT_IP_MODE", "value": os.environ["HARNESS_PUBLIC_ACTIVE_MODE"]}]
if os.environ.get("HARNESS_PUBLIC_SOURCE_COMMIT"):
    env.append({"name": "TR_PUBLIC_SOURCE_COMMIT", "value": os.environ["HARNESS_PUBLIC_SOURCE_COMMIT"]})
print(json.dumps({"metadata": {"name": "trusted-router-public-active"}, "spec": {"containers": [{"env": env}]}}, separators=(",", ":")))
PY
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router-public "* ]] \
      && [[ " $* " == *"status.traffic"* ]]; then
    if [ -f "${HARNESS_PROBE_TAG_STATE_DIR}/${region}" ]; then
      cat "${HARNESS_PROBE_TAG_STATE_DIR}/${region}"
    fi
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router-public "* ]] \
      && [[ " $* " == *"status.url"* ]]; then
    printf 'https://trusted-router-public-%s.a.run.app\n' "$region"
    exit 0
  fi
  if [ "${0##*/}" = "curl" ]; then
    url="${*: -1}"
    host="${url#*://}"
    host="${host%%/*}"
    path="/${url#*://*/}"
    [ "$path" = "//" ] && path="/"
    path="${path%%\?*}"
    if [[ "$host" == *.run.app ]]; then
      # A direct regional (or tag) URL: Cloud Run refuses it unless the
      # service's ingress is `all`, which no public deploy may set.
      direct_ingress="$(python3 - "$HARNESS_PUBLIC_INGRESS_STATE" "$host" <<'PY'
import json
import pathlib
import sys

state = json.loads(pathlib.Path(sys.argv[1]).read_text())
host = sys.argv[2]
print(next((ingress for region, ingress in state.items() if region in host), "all"))
PY
)"
      if [ "$direct_ingress" != "all" ]; then
        printf '403'
        exit 0
      fi
    else
      # The external load balancer. A broken candidate (the SMOKE_FAIL knobs)
      # answers through it once its region serves it.
      if [ "${HARNESS_PUBLIC_SMOKE_TRANSPORT_PATH:-}" = "$path" ]; then
        printf '000'
        exit 7
      fi
      # A 200 status line, part of a body, then a timeout (curl exit 28).
      if [ "${HARNESS_PUBLIC_SMOKE_TRUNCATED_PATH:-}" = "$path" ]; then
        if [ -n "$output_file" ]; then
          printf 'partial' >"$output_file"
        fi
        printf '200'
        exit 28
      fi
      if [ -n "${HARNESS_PUBLIC_SMOKE_FAIL_REGION:-}" ] \
          && [ "${HARNESS_PUBLIC_SMOKE_FAIL_PATH:-}" = "$path" ] \
          && [ "$(cat "${HARNESS_PUBLIC_SERVING_DIR}/${HARNESS_PUBLIC_SMOKE_FAIL_REGION}" 2>/dev/null)" \
            = "trusted-router-public-candidate-${HARNESS_PUBLIC_SMOKE_FAIL_REGION}" ]; then
        printf '500'
        exit 0
      fi
    fi
    if [ -n "$output_file" ]; then
      printf 'harness response body\n' >"$output_file"
    fi
    printf '200'
    exit 0
  fi
fi

if [ "${HARNESS_INTERNAL_SURFACE_SMOKE:-0}" = "1" ]; then
  region=""
  previous=""
  output_file=""
  header_file=""
  request_body=""
  ingress=""
  for argument in "$@"; do
    case "$argument" in
      --region=*) region="${argument#--region=}" ;;
      --region) previous="region"; continue ;;
      --ingress=*) ingress="${argument#--ingress=}" ;;
      --ingress) previous="ingress"; continue ;;
      -o) previous="output"; continue ;;
      --header) previous="header"; continue ;;
      --data) previous="data"; continue ;;
    esac
    case "$previous" in
      region) region="$argument" ;;
      ingress) ingress="$argument" ;;
      output) output_file="$argument" ;;
      header) header_file="${argument#@}" ;;
      data) request_body="$argument" ;;
    esac
    previous=""
  done
  if [[ " $* " == *" run deploy trusted-router-internal "* ]] \
      && [[ " $* " == *"status.latestCreatedRevisionName"* ]]; then
    python3 - "$HARNESS_INTERNAL_INGRESS_STATE" "$region" "$ingress" <<'PY'
import json
import pathlib
import sys
path = pathlib.Path(sys.argv[1])
state = json.loads(path.read_text())
state[sys.argv[2]] = sys.argv[3]
path.write_text(json.dumps(state, sort_keys=True) + "\n")
PY
    printf 'trusted-router-internal-candidate-%s\n' "$region"
    exit 0
  fi
  if [[ " $* " == *" run services update trusted-router-internal "* ]] \
      && [ -n "$ingress" ]; then
    python3 - "$HARNESS_INTERNAL_INGRESS_STATE" "$region" "$ingress" <<'PY'
import json
import pathlib
import sys
path = pathlib.Path(sys.argv[1])
state = json.loads(path.read_text())
state[sys.argv[2]] = sys.argv[3]
path.write_text(json.dumps(state, sort_keys=True) + "\n")
PY
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-internal "* ]] \
      && [[ " $* " == *" --update-tags="* ]]; then
    for argument in "$@"; do
      case "$argument" in
        --update-tags=*)
          assignment="${argument#--update-tags=}"
          printf '%s\n' "${assignment#*=}" >"${HARNESS_INTERNAL_PROBE_TAG_STATE_DIR}/${region}"
          ;;
      esac
    done
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-internal "* ]] \
      && [[ " $* " == *" --remove-tags="* ]]; then
    rm -f "${HARNESS_INTERNAL_PROBE_TAG_STATE_DIR}/${region}"
    exit 0
  fi
  if [[ " $* " == *" run services update-traffic trusted-router-internal "* ]] \
      && [[ " $* " == *"--to-revisions=trusted-router-internal-active=100"* ]] \
      && [ "${HARNESS_INTERNAL_RESTORE_FAIL_REGION:-}" = "$region" ]; then
    exit 1
  fi
  if [[ " $* " == *" run services describe trusted-router-internal "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    python3 - "$HARNESS_INTERNAL_INGRESS_STATE" "$HARNESS_INTERNAL_PROBE_TAG_STATE_DIR" "$region" <<'PY'
import json
import pathlib
import sys
region = sys.argv[3]
ingress = json.loads(pathlib.Path(sys.argv[1]).read_text())[region]
traffic = [{"percent": 100, "revisionName": "trusted-router-internal-active"}]
tag_path = pathlib.Path(sys.argv[2]) / region
if tag_path.is_file():
    traffic.append({"percent": 0, "revisionName": tag_path.read_text().strip(), "tag": "internal-revision-probe"})
print(json.dumps({
    "metadata": {"annotations": {"run.googleapis.com/ingress": ingress}},
    "status": {"traffic": traffic, "url": f"https://trusted-router-internal-{region}.a.run.app"},
}, separators=(",", ":")))
PY
    exit 0
  fi
  if [[ " $* " == *" run revisions describe trusted-router-internal-active "* ]] \
      && [[ " $* " == *" --format=json "* ]]; then
    python3 - "$HARNESS_INTERNAL_INGRESS_STATE" "$region" <<'PY'
import json
import pathlib
import sys
ingress = json.loads(pathlib.Path(sys.argv[1]).read_text())[sys.argv[2]]
mode = "untrusted" if ingress == "all" else "edge_header"
print(json.dumps({"metadata": {"name": "trusted-router-internal-active"}, "spec": {"containers": [{"env": [{"name": "TR_RATE_LIMIT_CLIENT_IP_MODE", "value": mode}]}]}}, separators=(",", ":")))
PY
    exit 0
  fi
  if [[ " $* " == *" run services describe trusted-router-internal "* ]] \
      && [[ " $* " == *"status.url"* ]]; then
    printf 'https://trusted-router-internal-%s.a.run.app\n' "$region"
    exit 0
  fi
  if [ "${0##*/}" = "curl" ]; then
    expected_body='{"api_key_lookup_hash":"0000000000000000000000000000000000000000000000000000000000000000","route_type":"deploy-smoke"}'
    if [ "$request_body" != "$expected_body" ]; then
      if [ -n "$output_file" ]; then
        printf '{"error":{"message":"Unexpected smoke request"}}\n' >"$output_file"
      fi
      printf '400'
      exit 0
    fi
    supplied_token=""
    if [ -n "$header_file" ] && [ -f "$header_file" ]; then
      supplied_token="$(sed -n 's/^Authorization: Bearer //p' "$header_file" | head -n 1)"
    fi
    expected_token="${HARNESS_INTERNAL_EXPECTED_TOKEN:-harness-internal-gateway-token-${HARNESS_INTERNAL_TOKEN_SUFFIX:-gggggggggggggggggggggggggggggggg}}"
    if [ -z "$supplied_token" ] || [ "$supplied_token" != "$expected_token" ]; then
      if [ -n "$output_file" ]; then
        printf '{"error":{"message":"Invalid internal service token"}}\n' >"$output_file"
      fi
      printf '401'
      exit 0
    fi
    smoke_code="${HARNESS_INTERNAL_SMOKE_HTTP_CODE:-401}"
    if [ -n "${HARNESS_INTERNAL_SMOKE_FAIL_REGION:-}" ] && \
        [[ "${*: -1}" == *"${HARNESS_INTERNAL_SMOKE_FAIL_REGION}"* ]]; then
      smoke_code="500"
    fi
    if [ -n "$output_file" ]; then
      if [ "${HARNESS_INTERNAL_SMOKE_BODY:-valid}" = "valid" ] && \
          [ "$smoke_code" = "401" ]; then
        printf '{"error":{"code":401,"message":"Invalid API key","type":"unauthorized","source":"router"}}\n' >"$output_file"
      elif [ "${HARNESS_INTERNAL_SMOKE_BODY:-}" = "substring" ]; then
        printf '{"error":{"code":401,"message":"Unexpected response containing Invalid API key"}}\n' >"$output_file"
      else
        printf '{"error":{"message":"Unexpected smoke response"}}\n' >"$output_file"
      fi
    fi
    printf '%s' "$smoke_code"
    exit 0
  fi
fi

if [ -n "${HARNESS_FAILURES:-}" ] && [ -f "$HARNESS_FAILURES" ]; then
  while IFS= read -r failure; do
    [ -n "$failure" ] || continue
    pattern="${failure%%$'\t'*}"
    message="${failure#*$'\t'}"
    if printf '%s' "$joined" | grep -Eq -- "$pattern"; then
      [ "$message" = "$failure" ] || printf '%s\n' "$message" >&2
      exit 1
    fi
  done < "$HARNESS_FAILURES"
fi

# The combined service's ingress, one file per region so parallel regional
# deploys never race: a `run deploy trusted-router` carrying --ingress writes
# it and `run services describe trusted-router` reads it back (above).
# HARNESS_ROLLOUT_IGNORE_INGRESS=1 models a deploy whose ingress did not take.
# HARNESS_ROLLOUT_READBACK_FAILURES=N makes the next N describes of the
# region after its deploy (the rollout's read-back comes first) fail as a
# describe error would.
if [ "${0##*/}" = "gcloud" ] \
    && [[ " $* " == *" run deploy trusted-router "* ]] \
    && [ -n "${HARNESS_ROLLOUT_INGRESS_DIR:-}" ]; then
  deploy_region=""
  deploy_ingress=""
  previous=""
  for argument in "$@"; do
    case "$previous" in
      region) deploy_region="$argument" ;;
      ingress) deploy_ingress="$argument" ;;
    esac
    previous=""
    case "$argument" in
      --region=*) deploy_region="${argument#--region=}" ;;
      --region) previous="region" ;;
      --ingress=*) deploy_ingress="${argument#--ingress=}" ;;
      --ingress) previous="ingress" ;;
    esac
  done
  if [ -n "$deploy_region" ] && [ -n "$deploy_ingress" ] \
      && [ "${HARNESS_ROLLOUT_IGNORE_INGRESS:-0}" != "1" ]; then
    printf '%s\n' "$deploy_ingress" >"${HARNESS_ROLLOUT_INGRESS_DIR}/${deploy_region}"
  fi
  if [ -n "$deploy_region" ] && [ "${HARNESS_ROLLOUT_READBACK_FAILURES:-0}" != "0" ]; then
    printf '%s\n' "$HARNESS_ROLLOUT_READBACK_FAILURES" \
      >"${HARNESS_ROLLOUT_INGRESS_DIR}/${deploy_region}.readback-failures"
  fi
fi

# Immutable artifact digest: rollout.sh pins the mutable image tag to it before
# any revision is created, so every region deploys the same artifact.
if [[ "$joined" == *"artifacts docker images describe"*"image_summary.digest"* ]]; then
  printf 'sha256:%064d\n' 0
  exit 0
fi

# URL-map validation is part of the safety gate under test. Do not let the
# generic success fallback launder a malformed candidate.
if [ "${0##*/}" = "gcloud" ] || [ "${0##*/}" = "gc" ]; then
  source_path=""
  for argument in "$@"; do
    case "$argument" in
      --source=*) source_path="${argument#--source=}" ;;
    esac
  done
  if [[ " $* " == *" compute url-maps validate "* ]]; then
    python3 - "$source_path" "${HARNESS_URL_MAP_NAME:-trusted-router-control-map}" <<'PY'
import json
import pathlib
import re
import sys

path = pathlib.Path(sys.argv[1])
expected_name = sys.argv[2]
try:
    candidate = json.loads(path.read_text())
except (OSError, json.JSONDecodeError) as exc:
    raise SystemExit(f"invalid URL-map candidate: {exc}")
if not isinstance(candidate, dict) or candidate.get("name") != expected_name:
    raise SystemExit("URL-map candidate has the wrong or missing name")
rejected = {"creationTimestamp", "id", "kind", "selfLink"}
def rejected_fields(value):
    if isinstance(value, dict):
        return rejected.intersection(value).union(
            *(rejected_fields(item) for item in value.values())
        )
    if isinstance(value, list):
        return set().union(*(rejected_fields(item) for item in value))
    return set()
present = sorted(rejected_fields(candidate))
if present:
    raise SystemExit(f"URL-map candidate has output-only fields: {present}")

services = []
def collect(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"defaultService", "service", "backendService"} and isinstance(item, str):
                services.append(item)
            collect(item)
    elif isinstance(value, list):
        for item in value:
            collect(item)
collect(candidate)
if not services or any(
    re.search(r"/global/backendServices/[^/]+$", service) is None
    for service in services
):
    raise SystemExit("URL-map candidate references an invalid backend")

if path.name.endswith(".public-candidate.json"):
    backend_names = {service.rsplit("/", 1)[-1] for service in services}
    expected = {
        "trusted-router-control-backend",
        "trusted-router-public-backend",
    }
    if not expected <= backend_names:
        raise SystemExit("public candidate does not reference both expected backends")
    matchers = candidate.get("pathMatchers") or []
    if not any(
        matcher.get("name") == "trusted-router-service-surfaces"
        and matcher.get("pathRules")
        for matcher in matchers
    ):
        raise SystemExit("public candidate has no service-surface path matcher")
PY
    exit $?
  fi
  if [[ " $* " == *" compute url-maps import "* ]]; then
    import_state="$HARNESS_URL_MAP_STATE"
    delayed_rollback=0
    if [[ "$source_path" == *".rollback-source.json" ]] \
        && [ "${HARNESS_URL_MAP_ROLLBACK_PENDING_READS:-0}" -gt 0 ]; then
      import_state="$HARNESS_URL_MAP_PENDING_STATE"
      delayed_rollback=1
    fi
    python3 - "$source_path" "$import_state" <<'PY'
import hashlib
import json
import pathlib
import sys

source = pathlib.Path(sys.argv[1])
state = pathlib.Path(sys.argv[2])
document = json.loads(source.read_text())
if not isinstance(document, dict) or not document.get("name"):
    raise SystemExit("refusing malformed URL-map import")
rejected = {"creationTimestamp", "id", "kind", "selfLink"}
def rejected_fields(value):
    if isinstance(value, dict):
        return rejected.intersection(value).union(
            *(rejected_fields(item) for item in value.values())
        )
    if isinstance(value, list):
        return set().union(*(rejected_fields(item) for item in value))
    return set()
present = sorted(rejected_fields(document))
if present:
    raise SystemExit(f"refusing URL-map import with output-only fields: {present}")
canonical = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
document["fingerprint"] = "harness-" + hashlib.sha256(canonical).hexdigest()[:24]
document.update(
    {
        "creationTimestamp": "2026-08-22T12:00:00.000-07:00",
        "id": "1234567890123456789",
        "kind": "compute#urlMap",
        "selfLink": (
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
            "global/urlMaps/trusted-router-control-map"
        ),
    }
)
state.write_text(json.dumps(document, separators=(",", ":")) + "\n")
PY
    import_rc=$?
    [ "$import_rc" -eq 0 ] || exit "$import_rc"
    if [ "$delayed_rollback" -eq 1 ]; then
      printf '%s\n' "$HARNESS_URL_MAP_ROLLBACK_PENDING_READS" \
        >"$HARNESS_URL_MAP_PENDING_READS_STATE"
      exit 1
    fi
    if [ "${HARNESS_URL_MAP_IMPORT_FAIL_AFTER_APPLY:-0}" = "1" ]; then
      exit 1
    fi
    if [ "${HARNESS_URL_MAP_KILL_AFTER_APPLY:-0}" = "1" ]; then
      kill -KILL "$PPID"
      exit 137
    fi
    exit 0
  fi
  if [[ " $* " == *" compute url-maps describe "* ]] \
      && [[ " $* " == *" --format=json "* ]] \
      && [ -s "$HARNESS_URL_MAP_STATE" ]; then
    if [ "${HARNESS_URL_MAP_POST_IMPORT_DESCRIBE_FAIL:-0}" = "1" ]; then
      exit 1
    fi
    if [ -s "$HARNESS_URL_MAP_PENDING_STATE" ]; then
      pending_reads="$(cat "$HARNESS_URL_MAP_PENDING_READS_STATE")"
      if [ "$pending_reads" -le 0 ]; then
        mv "$HARNESS_URL_MAP_PENDING_STATE" "$HARNESS_URL_MAP_STATE"
      else
        printf '%s\n' "$((pending_reads - 1))" \
          >"$HARNESS_URL_MAP_PENDING_READS_STATE"
      fi
    fi
    cat "$HARNESS_URL_MAP_STATE"
    exit 0
  fi
fi

if [ -n "${HARNESS_FIXTURES:-}" ] && [ -f "$HARNESS_FIXTURES" ]; then
  while IFS=$'\t' read -r pattern encoded_reply; do
    [ -n "$pattern" ] || continue
    if printf '%s' "$joined" | grep -Eq -- "$pattern"; then
      printf '%s' "$encoded_reply" | base64 --decode
      printf '\n'
      exit 0
    fi
  done < "$HARNESS_FIXTURES"
fi
printf '%s\n' "stub-output"
exit 0
"""

#: The stub that stands in for the gate. It records that it was CALLED and with
#: what, and exits with whatever the test told it to. Both assertions read this.
_VERIFIER_STUB = r"""#!/usr/bin/env bash
{ printf 'verify_cloud_complete.sh'; for a in "$@"; do printf '\t%s' "$a"; done; printf '\n'; } \
  >> "$HARNESS_ARGV_LOG"
printf 'stub verifier: pretending to check %s (rc=%s)\n' "$*" "${HARNESS_VERIFIER_RC:-0}" >&2
exit "${HARNESS_VERIFIER_RC:-0}"
"""

_ECR = "330422590279.dkr.ecr.eu-west-3.amazonaws.com/trusted-router"
_DIGEST = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
_AWS_SERVICE_ARN = (
    "arn:aws:apprunner:eu-west-3:330422590279:service/tr-eu/harness-service-id"
)
_SYNTHETIC_INGEST_SERVICE_JSON = json.dumps(
    {
        "metadata": {
            "name": "trusted-router-billing",
            "annotations": {
                "run.googleapis.com/ingress": "internal-and-cloud-load-balancing"
            },
        },
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "env": [
                                {"name": "TR_SERVICE_SURFACE", "value": "internal"},
                                {
                                    "name": "TR_OBSERVER_INTERNAL_TOKEN",
                                    "valueFrom": {
                                        "secretKeyRef": {
                                            "name": "trustedrouter-observer-internal-token",
                                            "key": "latest",
                                        }
                                    },
                                },
                                {
                                    "name": "TR_INTERNAL_GATEWAY_TOKEN",
                                    "valueFrom": {
                                        "secretKeyRef": {
                                            "name": "trustedrouter-internal-gateway-token",
                                            "key": "latest",
                                        }
                                    },
                                },
                                {
                                    "name": "TR_OPERATOR_TOKEN",
                                    "valueFrom": {
                                        "secretKeyRef": {
                                            "name": "trustedrouter-operator-token",
                                            "key": "latest",
                                        }
                                    },
                                },
                                {
                                    "name": "TR_OPERATOR_IDENTITIES",
                                    "valueFrom": {
                                        "secretKeyRef": {
                                            "name": "trustedrouter-operator-identities",
                                            "key": "latest",
                                        }
                                    },
                                },
                            ]
                        }
                    ]
                }
            }
        },
    },
    separators=(",", ":"),
)
_SYNTHETIC_COMBINED_JOB_JSON = json.dumps(
    {
        "metadata": {"name": "trusted-router-synthetic-harness"},
        "spec": {
            # gcloud prints annotations on the execution template; the task
            # template under it has only a spec.
            "template": {
                "metadata": {
                    "annotations": {
                        "run.googleapis.com/client-name": "gcloud",
                        "run.googleapis.com/client-version": "1.0.0",
                        "run.googleapis.com/execution-environment": "gen2",
                    }
                },
                "spec": {
                    "template": {
                        "spec": {
                            "serviceAccountName": (
                                "44325983244-compute@developer.gserviceaccount.com"
                            ),
                            "containers": [
                                {
                                    "image": "example.invalid/trusted-router:old",
                                    "env": [
                                        {
                                            "name": "TR_SERVICE_SURFACE",
                                            "value": "combined",
                                        },
                                        {
                                            "name": "TR_INTERNAL_GATEWAY_TOKEN",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": (
                                                        "trustedrouter-internal-gateway-token"
                                                    ),
                                                    "key": "latest",
                                                }
                                            },
                                        },
                                        {
                                            "name": "TR_OPERATOR_TOKEN",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": "trustedrouter-operator-token",
                                                    "key": "latest",
                                                }
                                            },
                                        },
                                        {
                                            "name": "TR_OPERATOR_IDENTITIES",
                                            "valueFrom": {
                                                "secretKeyRef": {
                                                    "name": (
                                                        "trustedrouter-operator-identities"
                                                    ),
                                                    "key": "latest",
                                                }
                                            },
                                        },
                                    ],
                                }
                            ],
                        },
                    }
                }
            }
        },
    }
)

_SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_DOC = json.loads(_SYNTHETIC_COMBINED_JOB_JSON)
_SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_DOC["spec"]["template"]["spec"]["template"]["spec"][
    "containers"
][0]["env"] = [
    (
        {"name": "TR_OPERATOR_IDENTITIES", "value": "ops-pre-migration@example.com"}
        if entry["name"] == "TR_OPERATOR_IDENTITIES"
        else entry
    )
    for entry in _SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_DOC["spec"]["template"]["spec"][
        "template"
    ]["spec"]["containers"][0]["env"]
]
SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_JSON = json.dumps(
    _SYNTHETIC_COMBINED_JOB_PRE_MIGRATION_DOC
)

_PUBLIC_SURFACE_LEGACY_SERVICE_JSON = json.dumps(
    {
        "status": {
            "traffic": [
                {"percent": 100, "revisionName": "trusted-router-active"}
            ]
        }
    },
    separators=(",", ":"),
)
_PUBLIC_SURFACE_PUBLIC_SERVICE_JSON = json.dumps(
    {
        "metadata": {
            "annotations": {"run.googleapis.com/ingress": "all"}
        },
        "status": {
            "traffic": [
                {"percent": 100, "revisionName": "trusted-router-public-active"}
            ]
        }
    },
    separators=(",", ":"),
)
_PUBLIC_SURFACE_LEGACY_ENV = {
    "TR_RELEASE": "cb16dcc",
    "TR_TRUSTED_DOMAIN": "trustedrouter.com",
    "TR_TRUSTED_DOMAIN_ALIASES": "allyrouter.com,uptimerouter.com",
    "TR_API_BASE_URL": "https://api.trustedrouter.com/v1",
    "TR_SUPPORT_EMAIL": "help@trustedrouter.com",
    "TR_GCP_PROJECT_ID": "quill-cloud-proxy",
    "TR_REGIONS": "us-central1,us-east4,europe-west4,southamerica-east1",
    "TR_PRIMARY_REGION": "us-central1",
    "TR_STORAGE_BACKEND": "spanner-clickhouse",
    "TR_SPANNER_INSTANCE_ID": "trusted-router-nam6",
    "TR_SPANNER_DATABASE_ID": "trusted-router",
    "TR_SPANNER_POOL_SIZE": "8",
    "TR_GENERATION_RECORDS_ENABLED": "true",
    "TR_REQUEST_RECORD_WRITE_MODE": "typed",
    "TR_SETTLE_OUTBOX_ENABLED": "true",
    "TR_ANALYTICS_OUTBOX_ENABLED": "true",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_URL": "http://10.128.15.10:8123",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_USER": "tr_control_read",
    "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_DATABASE": "tr",
    "TR_TRUST_GCP_SOURCE_COMMIT": "source-commit",
    "TR_TRUST_GCP_IMAGE_REFERENCE": "gcp-image-reference",
    "TR_TRUST_GCP_IMAGE_DIGEST": "sha256:" + "2" * 64,
    "TR_TRUST_GCP_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/gcp-release.json"
    ),
    "TR_TRUST_GCP_RELEASE_FALLBACK_URLS": (
        "https://raw.githubusercontent.com/Lore-Hex/quill-cloud-proxy/"
        "main/trust-page/gcp-release.json"
    ),
    "TR_TRUST_AWS_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/aws-release.json"
    ),
    "TR_TRUST_AZURE_RELEASE_URL": (
        "https://trust.trustedrouter.com/trust/azure-release.json"
    ),
}
_PUBLIC_SURFACE_LEGACY_REVISION_JSON = json.dumps(
    {
        "spec": {
            "containers": [
                {
                    "image": (
                        "us-central1-docker.pkg.dev/quill-cloud-proxy/"
                        "trusted-router/trusted-router@sha256:" + "1" * 64
                    ),
                    "env": [
                        *(
                            {"name": name, "value": value}
                            for name, value in _PUBLIC_SURFACE_LEGACY_ENV.items()
                        ),
                        *(
                            {
                                "name": name,
                                "valueFrom": {
                                    "secretKeyRef": {
                                        "name": secret,
                                        "key": "latest",
                                    }
                                },
                            }
                            for name, secret in (
                                ("TR_GOOGLE_CLIENT_ID", "legacy-google-id"),
                                ("TR_GOOGLE_CLIENT_SECRET", "legacy-google-secret"),
                                ("TR_GITHUB_CLIENT_ID", "legacy-github-id"),
                                ("TR_GITHUB_CLIENT_SECRET", "legacy-github-secret"),
                            )
                        ),
                    ],
                }
            ]
        }
    },
    separators=(",", ":"),
)
_PUBLIC_SURFACE_PUBLIC_REVISION_JSON = json.dumps(
    {
        "metadata": {"name": "trusted-router-public-active"},
        "spec": {
            "containers": [
                {
                    "env": [
                        {
                            "name": "TR_RATE_LIMIT_CLIENT_IP_MODE",
                            "value": "edge_header",
                        }
                    ]
                }
            ]
        },
    },
    separators=(",", ":"),
)
_BACKENDS = "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/global/backendServices/"
#: The live control map's shape for the website host: its matcher defaults to
#: the public backend and sends only API paths to the control backend.
PUBLIC_SURFACE_ROUTED_MAP: dict[str, object] = {
    "name": "trusted-router-control-map",
    "defaultService": _BACKENDS + "trusted-router-public-backend",
    "hostRules": [
        {"hosts": ["trustedrouter.com", "www.trustedrouter.com"],
         "pathMatcher": "trusted-router-service-surfaces"},
        {"hosts": ["nytex.com"], "pathMatcher": "exchange-nytex"},
    ],
    "pathMatchers": [
        {
            "name": "trusted-router-service-surfaces",
            "defaultService": _BACKENDS + "trusted-router-public-backend",
            "pathRules": [
                {"paths": ["/v1/models", "/v1/models/*"],
                 "service": _BACKENDS + "trusted-router-public-backend"},
                {"paths": ["/v1", "/v1/*", "/console", "/console/*"],
                 "service": _BACKENDS + "trusted-router-control-backend"},
            ],
        },
        {"name": "exchange-nytex", "defaultService": _BACKENDS + "trusted-router-control-backend"},
    ],
}
_PUBLIC_EDGE_LIVE_MAP_JSON = json.dumps(
    {
        "creationTimestamp": "2026-08-22T12:00:00.000-07:00",
        "id": "1234567890123456789",
        "kind": "compute#urlMap",
        "name": "trusted-router-control-map",
        "fingerprint": "source-fingerprint",
        "selfLink": (
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
            "global/urlMaps/trusted-router-control-map"
        ),
        "defaultService": (
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
            "global/backendServices/trusted-router-control-backend"
        ),
    },
    separators=(",", ":"),
)
_PUBLIC_EDGE_ROUTED_SERVICE_JSON = json.dumps(
    {
        "metadata": {
            "annotations": {
                "run.googleapis.com/ingress": "internal-and-cloud-load-balancing"
            }
        },
        "status": {
            "traffic": [{"revisionName": "trusted-router-public-active", "percent": 100}]
        },
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "env": [
                                {
                                    "name": "TR_RATE_LIMIT_CLIENT_IP_MODE",
                                    "value": "edge_header",
                                }
                            ]
                        }
                    ]
                }
            }
        },
    },
    separators=(",", ":"),
)

# Deploy-address bindings: each runtime env var references a Secret Manager
# secret whose container is declared in infra/deploy_address_secrets.tf and
# whose versions are added by hand, so no deploy script holds a literal address.
DEPLOY_ADDRESS_SECRETS = {
    "TR_OPERATOR_IDENTITIES": "trustedrouter-operator-identities",
    "TR_RETIREMENT_NOTICES_PREVIEW_EMAIL": (
        "trustedrouter-retirement-notices-preview-email"
    ),
    "TR_PARTNER_INQUIRY_EMAIL": "trustedrouter-partner-inquiry-email",
}

_INTERNAL_SURFACE_LEGACY_ENV = {
    **_PUBLIC_SURFACE_LEGACY_ENV,
    "TR_GENERATION_RECORDS_ENABLED": "true",
    "TR_REQUEST_RECORD_WRITE_MODE": "typed",
    "TR_SETTLE_OUTBOX_ENABLED": "true",
    "TR_ANALYTICS_OUTBOX_ENABLED": "true",
    "TR_OPERATIONAL_ANALYTICS_OUTBOX_ENABLED": "true",
    "TR_USER_MODELS_DISPATCH_ENABLED": "true",
    "TR_FEDERATION_HOME_BASE_URL": "https://trustedrouter.com/v1",
    "TR_FEDERATION_DEFERRED_SETTLEMENT_ENABLED": "true",
}
_INTERNAL_SECRET_BINDINGS = (
    ("TR_INTERNAL_GATEWAY_TOKEN", "trustedrouter-internal-gateway-token"),
    ("TR_OPERATOR_TOKEN", "trustedrouter-operator-token"),
    ("TR_OPERATOR_IDENTITIES", "trustedrouter-operator-identities"),
    ("TR_OBSERVER_INTERNAL_TOKEN", "trustedrouter-observer-internal-token"),
    ("TR_SYNTHETIC_MONITOR_API_KEY", "trustedrouter-synthetic-monitor-api-key"),
    ("TR_STAGE_D_PROBE_API_KEY", "trustedrouter-stage-d-probe-api-key"),
    ("TR_SENTRY_DSN", "trustedrouter-sentry-dsn"),
    ("TR_FEDERATION_PEER_TOKEN", "trustedrouter-federation-peer-token"),
    ("TR_FEDERATION_HOME_TOKEN", "trustedrouter-federation-home-token"),
    (
        "TR_FEDERATION_CREDIT_INBOUND_TOKEN",
        "trustedrouter-federation-credit-inbound-token",
    ),
    ("TR_FEDERATION_CREDIT_PEER_TOKEN", "trustedrouter-federation-credit-peer-token"),
    (
        "TR_FEDERATION_SETTLEMENT_INBOUND_TOKENS",
        "trustedrouter-federation-settlement-inbound-tokens",
    ),
    (
        "TR_FEDERATION_SETTLEMENT_HOME_TOKEN",
        "trustedrouter-federation-settlement-home-token",
    ),
    (
        "TR_OPERATIONAL_ANALYTICS_CLICKHOUSE_PASSWORD",
        "trustedrouter-clickhouse-control-read-password",
    ),
)
_INTERNAL_SURFACE_LEGACY_REVISION_JSON = json.dumps(
    {
        "spec": {
            "containers": [
                {
                    "image": (
                        "us-central1-docker.pkg.dev/quill-cloud-proxy/"
                        "trusted-router/trusted-router@sha256:" + "1" * 64
                    ),
                    "env": [
                        *(
                            {"name": name, "value": value}
                            for name, value in _INTERNAL_SURFACE_LEGACY_ENV.items()
                        ),
                        *(
                            {
                                "name": name,
                                "valueFrom": {
                                    "secretKeyRef": {"name": secret, "key": "latest"}
                                },
                            }
                            for name, secret in _INTERNAL_SECRET_BINDINGS
                        ),
                    ],
                }
            ]
        }
    },
    separators=(",", ":"),
)
_INTERNAL_IAM_POLICY_JSON = json.dumps(
    {
        "bindings": [
            {
                "role": "roles/spanner.databaseUser",
                "members": [
                    "serviceAccount:tr-internal@quill-cloud-proxy.iam.gserviceaccount.com"
                ],
            },
            {
                "role": "roles/bigtable.user",
                "members": [
                    "serviceAccount:tr-internal@quill-cloud-proxy.iam.gserviceaccount.com"
                ],
            },
            {
                "role": "roles/secretmanager.secretAccessor",
                "members": [
                    "serviceAccount:tr-internal@quill-cloud-proxy.iam.gserviceaccount.com"
                ],
            },
        ]
    },
    separators=(",", ":"),
)
_INTERNAL_EDGE_ROUTED_SERVICE_JSON = json.dumps(
    {
        "metadata": {
            "annotations": {
                "run.googleapis.com/ingress": "internal-and-cloud-load-balancing"
            }
        },
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "env": [
                                {"name": "TR_SERVICE_SURFACE", "value": "internal"},
                                {
                                    "name": "TR_RATE_LIMIT_CLIENT_IP_MODE",
                                    "value": "edge_header",
                                },
                            ]
                        }
                    ]
                }
            }
        },
    },
    separators=(",", ":"),
)
_INTERNAL_BACKEND_JSON = json.dumps(
    {
        "enableCDN": False,
        "securityPolicy": (
            "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
            "global/securityPolicies/trusted-router-internal-edge"
        ),
        "customRequestHeaders": [
            "X-TrustedRouter-Client-IP:{client_ip_address}"
        ],
    },
    separators=(",", ":"),
)
_BACKEND_BASE = (
    "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
    "global/backendServices/"
)
# This fixture is rendered during collection, before pytest fixtures can patch
# the reader. Scope the baseline here and restore the production reader at once.
with patch.object(URL_MAP, "terminal_route_enabled", return_value=BASELINE_TERMINAL_ROUTE_ENABLED):
    _INTERNAL_EDGE_LIVE_MAP_JSON = json.dumps(
        URL_MAP.rewrite_url_map(
            json.loads(_PUBLIC_EDGE_LIVE_MAP_JSON),
            public_backend=_BACKEND_BASE + "trusted-router-public-backend",
            actions_backend=_BACKEND_BASE + "trusted-router-control-backend",
            control_backend=_BACKEND_BASE + "trusted-router-control-backend",
            internal_backend=_BACKEND_BASE + "trusted-router-control-backend",
            domains=("trustedrouter.com", "allyrouter.com", "uptimerouter.com"),
        ),
        separators=(",", ":"),
    )


def live_schedule_targets(*inputs: str | None, target_id: str = "synthetic") -> str:
    """What `aws events list-targets-by-rule --output json` prints for the
    observer's rule: one target per given Input (None = a target with no Input,
    as one using an InputTransformer would be)."""
    targets = []
    for value in inputs:
        target: dict[str, str] = {
            "Id": target_id,
            "Arn": "arn:aws:events:eu-west-3:330422590279:api-destination/tr-eu-synthetic-run/harness",
        }
        if value is not None:
            target["Input"] = value
        targets.append(target)
    return json.dumps({"Targets": targets})


@dataclass(frozen=True)
class ScriptFixture:
    """What one script needs in order to reach its own last line under stubs."""

    #: Environment the script legitimately requires from its operator. These are
    #: INPUTS a human types, not state the harness is inventing.
    env: dict[str, str] = field(default_factory=dict)
    #: ``(extended-regex over "<command> <argv...>", stdout)`` in priority order.
    responses: tuple[tuple[str, str], ...] = ()
    #: Extended regexes whose matching command must exit 1 instead of succeeding.
    #: A regex may be followed by a TAB and the text the failing command prints
    #: on stderr, for scripts that classify a failure by its message.
    failures: tuple[str, ...] = ()
    #: Files to create under ``$HOME`` before the run, path -> contents.
    home_files: dict[str, str] = field(default_factory=dict)
    #: Commands legitimately issued AFTER the gate has answered, as regexes over
    #: the joined argv. Only cleanup belongs here — an EXIT trap tearing down
    #: something the script created. Provisioning after the gate means the gate
    #: checked a cloud that did not exist yet, which is what the old "must be in
    #: the last N lines" rule was reaching for.
    cleanup_after_gate: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # The stub matches with ``grep -E``. macOS grep also takes Python's
        # ``(?:...)`` and ``\d``; GNU grep does not, so such a fixture passes on
        # a Mac and never matches on the Linux runners.
        for pattern in (*(pattern for pattern, _ in self.responses), *self.failures):
            if "(?" in pattern or r"\d" in pattern:
                raise ValueError(f"not a POSIX extended regex: {pattern!r}")


# The one legacy revision receiving 100% of primary traffic. rollout.sh reads
# its sticky operator pins (the Stripe account id) and nothing else from it;
# tests append the pin they want preserved.
_ROLLOUT_ACTIVE_REVISION_JSON = json.dumps(
    {
        "metadata": {
            "name": "trusted-router-active",
            "creationTimestamp": "2026-09-01T00:00:00Z",
        },
        "spec": {
            "containers": [
                {
                    "env": [
                        {"name": "TR_RELEASE", "value": "abc12345"},
                        {"name": "TR_STORAGE_BACKEND", "value": "spanner-clickhouse"},
                        {"name": "TR_REQUEST_RECORD_WRITE_MODE", "value": "typed"},
                        {"name": "TR_GENERATION_RECORDS_ENABLED", "value": "true"},
                    ]
                }
            ]
        },
    },
    separators=(",", ":"),
)


#: The retired spend-lease soak job and its schedule are already gone:
#: An explicit not-found response is the steady state; scripts delete only what
#: a describe still finds. Any other lookup failure aborts the deploy.
_RETIRED_SOAK_ABSENT = (
    r"scheduler jobs describe trusted-router-spend-lease-soak-"
    "\tERROR: (gcloud.scheduler.jobs.describe) NOT_FOUND: Job not found.",
    r"run jobs describe trusted-router-spend-lease-soak-"
    "\tERROR: (gcloud.run.jobs.describe) Cannot find job "
    "[trusted-router-spend-lease-soak-us-central1].",
)

SCRIPT_FIXTURES: dict[str, ScriptFixture] = {
    "scripts/deploy/ramp_secondaries.sh": ScriptFixture(
        env={
            "PREV_EU": "trusted-router-01300-euold",
            "PREV_US_EAST4": "trusted-router-01300-useold",
            "PREV_SOUTHAMERICA_EAST1": "trusted-router-01300-saold",
            "NEW_EU": "trusted-router-01301-eunew",
            "NEW_US_EAST4": "trusted-router-01301-usenew",
            "NEW_SOUTHAMERICA_EAST1": "trusted-router-01301-sanew",
            "TR_DEPLOY_HOLD_REGIONS": "all",
            "TR_DEPLOY_MUTEX_OPERATION": "harness-secondary-operation",
            "TR_DEPLOY_MUTEX_GENERATION": "1",
            "HARNESS_CLOUD_RUN_TRAFFIC": (
                "europe-west4=trusted-router-01300-euold:100;"
                "us-east4=trusted-router-01300-useold:100;"
                "southamerica-east1=trusted-router-01300-saold:100"
            ),
        }
    ),
    "scripts/deploy/rollout.sh": ScriptFixture(
        env={
            "TR_ALLOW_DEPLOYED_COMBINED_SURFACE": "true",
            "TR_DEPLOY_MUTEX_OPERATION": "harness-rollout-operation",
            "TR_DEPLOY_MUTEX_GENERATION": "1",
            "TR_DEPLOY_TARGET_REGIONS": "us-central1",
            "TR_DEPLOY_NO_TRAFFIC": "1",
            "TR_DEPLOY_RECONCILE_LB": "0",
            "IMAGE_TAG": "harness-candidate",
            "TR_REQUEST_RECORD_WRITE_MODE": "typed",
            "TR_STORAGE_BACKEND": "spanner-clickhouse",
            "TR_GENERATION_RECORDS_ENABLED": "true",
            "TR_DEPLOY_RELEASE_ID": "abc12345",
            "TR_DEPLOY_SOURCE_REVISION": "abc12345" + "0" * 32,
            # Reuse the stateful legacy-service tag behavior in the harness.
            "HARNESS_PUBLIC_SURFACE_SMOKE": "1",
        },
        responses=(
            (
                r"backend-services describe trusted-router-control(-terminal-c1)?-backend --global --format=json",
                json.dumps({
                    "loadBalancingScheme": "EXTERNAL_MANAGED",
                    "securityPolicy": "global/securityPolicies/trusted-router-legacy-edge",
                    "customRequestHeaders": ["X-TrustedRouter-Client-IP:{client_ip_address}"],
                }),
            ),
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"secrets list --format=value\(name\)",
                "\n".join(DEPLOY_ADDRESS_SECRETS.values()),
            ),
            (
                r"secrets versions describe latest --secret=("
                + "|".join(DEPLOY_ADDRESS_SECRETS.values())
                + r") --format=value\(state\)",
                "ENABLED",
            ),
            # Readers go through the private ClickHouse load balancer, then each
            # replica in reverse name order; a failed or empty lookup fails the
            # rollout.
            (r"compute addresses describe tr-clickhouse-ilb", "10.128.0.250"),
            (
                r"compute instances list .*tr-clickhouse",
                "10.128.0.34\n10.128.0.28\n10.128.15.214",
            ),
            # spanner-clickhouse requires typed generation records; rollout.sh
            # then checks that the tr_generation table exists before rendering
            # them.
            (
                r"spanner databases execute-sql .*INFORMATION_SCHEMA.TABLES"
                r" WHERE table_name='tr_generation'",
                "1",
            ),
            (
                r"run revisions describe trusted-router-active .*--format=json",
                _ROLLOUT_ACTIVE_REVISION_JSON,
            ),
            (
                r"run revisions list .*--limit=10",
                "trusted-router-candidate True",
            ),
            (
                r"run services describe trusted-router .*status.url",
                "https://trusted-router-hash-uc.a.run.app",
            ),
        ),
    ),
    "scripts/deploy/internal_surface.sh": ScriptFixture(
        env={"HARNESS_INTERNAL_SURFACE_SMOKE": "1"},
        responses=(
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"run services describe trusted-router .*--format=json",
                _PUBLIC_SURFACE_LEGACY_SERVICE_JSON,
            ),
            (
                r"run revisions describe trusted-router-active .*--format=json",
                _INTERNAL_SURFACE_LEGACY_REVISION_JSON,
            ),
            (r"spanner databases get-iam-policy", _INTERNAL_IAM_POLICY_JSON),
            (r"bigtable instances get-iam-policy", _INTERNAL_IAM_POLICY_JSON),
            (r"secrets get-iam-policy", _INTERNAL_IAM_POLICY_JSON),
            (
                r"secrets versions access latest.*trustedrouter-internal-gateway-token",
                "harness-internal-gateway-token-" + "g" * 32,
            ),
        ),
    ),
    "scripts/deploy/internal_surface_edge.sh": ScriptFixture(
        responses=(
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"run services describe trusted-router-internal .*--format=json",
                _INTERNAL_EDGE_ROUTED_SERVICE_JSON,
            ),
            (
                r"backend-services describe trusted-router-internal-backend"
                r" .*--format=json",
                _INTERNAL_BACKEND_JSON,
            ),
            (
                r"backend-services describe trusted-router-internal-backend"
                r" .*value[(]selfLink[)]",
                "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                "global/backendServices/trusted-router-internal-backend",
            ),
            (
                r"backend-services describe trusted-router-public-backend"
                r" .*value[(]selfLink[)]",
                "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                "global/backendServices/trusted-router-public-backend",
            ),
            (
                r"backend-services describe trusted-router-control-backend"
                r" .*value[(]selfLink[)]",
                "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                "global/backendServices/trusted-router-control-backend",
            ),
            (
                r"backend-services describe trusted-router-control-backend"
                r" .*value[(]loadBalancingScheme[)]",
                "EXTERNAL_MANAGED",
            ),
            (
                r"url-maps describe trusted-router-control-map .*--format=json",
                _INTERNAL_EDGE_LIVE_MAP_JSON,
            ),
        ),
    ),
    "scripts/deploy/public_surface.sh": ScriptFixture(
        env={"HARNESS_PUBLIC_SURFACE_SMOKE": "1"},
        responses=(
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"run revisions describe trusted-router-active .*--format=json",
                _PUBLIC_SURFACE_LEGACY_REVISION_JSON,
            ),
            (
                r"run services describe trusted-router-public .*--format=json",
                _PUBLIC_SURFACE_PUBLIC_SERVICE_JSON,
            ),
            (
                r"run revisions describe trusted-router-public-active .*--format=json",
                _PUBLIC_SURFACE_PUBLIC_REVISION_JSON,
            ),
            (
                r"url-maps describe trusted-router-control-map .*--format=json",
                json.dumps(PUBLIC_SURFACE_ROUTED_MAP, separators=(",", ":")),
            ),
        ),
    ),
    "scripts/deploy/public_surface_edge.sh": ScriptFixture(
        responses=(
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"run services describe trusted-router-public .*--format=json",
                _PUBLIC_EDGE_ROUTED_SERVICE_JSON,
            ),
            (
                r"run revisions describe trusted-router-public-active .*--format=json",
                _PUBLIC_SURFACE_PUBLIC_REVISION_JSON,
            ),
            (
                r"backend-services describe trusted-router-public-backend .*--format=json",
                json.dumps({
                    "customRequestHeaders": [
                        "X-TrustedRouter-Client-IP:{client_ip_address}"
                    ],
                }),
            ),
            (
                r"backend-services describe trusted-router-public-backend"
                r" .*securityPolicy[.]basename",
                "trusted-router-public-edge",
            ),
            (
                r"backend-services describe trusted-router-public-backend"
                r" .*value[(]selfLink[)]",
                "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                "global/backendServices/trusted-router-public-backend",
            ),
            (
                r"backend-services describe trusted-router-control-backend"
                r" .*value[(]selfLink[)]",
                "https://www.googleapis.com/compute/v1/projects/quill-cloud-proxy/"
                "global/backendServices/trusted-router-control-backend",
            ),
            (
                r"backend-services describe trusted-router-control-backend"
                r" .*value[(]loadBalancingScheme[)]",
                "EXTERNAL_MANAGED",
            ),
            (
                r"url-maps describe trusted-router-control-map .*--format=json",
                _PUBLIC_EDGE_LIVE_MAP_JSON,
            ),
        ),
    ),
    "scripts/deploy/aws_eu_clickhouse.sh": ScriptFixture(
        responses=(
            (r"ssm get-command-invocation.*--query Status", "Success"),
            (
                r"secretsmanager describe-secret.*tr-eu-clickhouse-read-password.*--query ARN",
                "arn:aws:secretsmanager:eu-west-3:123456789012:secret:quill/tr-eu-clickhouse-read-password-harness",
            ),
        ),
    ),
    # GCP's out-of-band check needs nothing from an operator: it runs the gate,
    # retries while a Cloud Run revision takes traffic, and returns the gate's
    # status. Listed explicitly rather than falling through to the default so
    # that "GCP is in the harness" is visible here and not only in the registry.
    # `sleep` is stubbed, so its retry loop costs the suite nothing.
    "scripts/deploy/verify_gcp_complete.sh": ScriptFixture(),
    "scripts/deploy/aws_eu_control_plane.sh": ScriptFixture(
        # PCR0 is a required operator input: the script refuses to run without
        # the enclave measurement to pin, which is the point of the probe.
        env={
            "ATTESTATION_PCR0": "0" * 96,
            # The mirrored harness checkout deliberately has no .git. Supply
            # the source tag and exercise the real gate in break-glass mode;
            # its cloud/status reads remain stubbed and it still prints their
            # real (UNKNOWN) results before proceeding.
            "TAG": "abcdef0",
            "TR_CLOUD_BAKE_OVERRIDE": "deploy-script harness isolation",
        },
        responses=(
            (
                r"secretsmanager describe-secret.*quill/tr-eu-clickhouse-read-password",
                "arn:aws:secretsmanager:eu-west-3:123456789012:secret:quill/tr-eu-clickhouse-read-password-harness",
            ),
            # It deploys by DIGEST and then refuses to believe App Runner until
            # the service reports it is serving that exact digest.
            (r"ecr describe-images", _DIGEST),
            (
                r"secretsmanager get-secret-value.*trustedrouter-observer-internal-token",
                "harness-observer-token",
            ),
            (
                r"secretsmanager get-secret-value.*trustedrouter-internal-gateway-token",
                "harness-legacy-gateway-token",
            ),
            (
                r"apprunner describe-auto-scaling-configuration",
                "10\t1\t4\tarn:aws:apprunner:eu-west-3:330422590279:"
                "autoscalingconfiguration/tr-eu-observer-bounded/1/config-id",
            ),
            (
                r"apprunner describe-service.*AutoScalingConfigurationSummary",
                "arn:aws:apprunner:eu-west-3:330422590279:"
                "autoscalingconfiguration/tr-eu-observer-bounded/1/config-id",
            ),
            (r"apprunner describe-service.*HealthCheckConfiguration", "TCP"),
            (
                r"apprunner describe-service.*Service\.ServiceUrl",
                "observer.eu-west-3.awsapprunner.com",
            ),
            (r"apprunner describe-service.*ImageIdentifier", f"{_ECR}@{_DIGEST}"),
            (r"apprunner describe-service.*Service\.Status", "RUNNING"),
            (r"apprunner list-services", "arn:aws:apprunner:eu-west-3:330422590279:service/tr-eu"),
            (r"apprunner create-service", _AWS_SERVICE_ARN),
            (
                r"wafv2 list-web-acls",
                "acl-id\tarn:aws:wafv2:eu-west-3:330422590279:regional/webacl/"
                "trusted-router-app-runner-edge/acl-id",
            ),
            (
                r"wafv2 get-web-acl-for-resource",
                "arn:aws:wafv2:eu-west-3:330422590279:regional/webacl/"
                "trusted-router-app-runner-edge/acl-id",
            ),
            (
                r"wafv2 get-web-acl",
                '{"LockToken":"lock","WebACL":{"Rules":['
                '{"Name":"HighRatePerIpBlock","Action":{"Block":{}},'
                '"Statement":{"RateBasedStatement":{"AggregateKeyType":"IP"}}},'
                '{"Name":"AwsManagedCommon","Statement":'
                '{"ManagedRuleGroupStatement":{"VendorName":"AWS"}}}]}}',
            ),
            # It waits for the EventBridge API-key connection to authorize.
            (r"events describe-connection", "AUTHORIZED"),
            # The target's Input is owned by infra/aws_synthetic_monitoring.tf;
            # the script reads the live target and carries its Input forward.
            # The Input here is the string Terraform's jsonencode writes
            # (sorted keys, no spaces).
            (
                r"events list-targets-by-rule",
                live_schedule_targets(
                    '{"detach":true,"monitor_region":"eu-west-3","rotation_count":8}'
                ),
            ),
        ),
        cleanup_after_gate=(
            r"gcloud storage buckets describe gs://tr-deploy-mutex-quill-cloud-proxy --format=json",
            r"gcloud storage objects describe gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json .*",
            r"gcloud storage cp gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json#[0-9]+ .*",
            r"gcloud storage cp .*/state[.]json gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json --if-generation-match=[0-9]+",
        ),
    ),
    "scripts/deploy/aws_eu_north_clickhouse.sh": ScriptFixture(
        env={"TR_STOCKHOLM_REPLICA_WIRED": "1"},
        responses=(
            # It computes a non-overlapping CIDR for the second VPC from the
            # first one's, in real ipaddress arithmetic.
            (r"ec2 describe-vpcs.*CidrBlock", "10.50.0.0/16"),
            (r"ec2 describe-vpcs", "vpc-05b829b9cae6a9cd8"),
            # It refuses to build the inter-region path unless the Paris
            # subnet it found really is in the Paris VPC.
            (r"ec2 describe-subnets.*Subnets\[0\]\.VpcId", "vpc-05b829b9cae6a9cd8"),
            (r"describe-transit-gateway", "available"),
            (r"--query .?State", "available"),
        ),
    ),
    "scripts/deploy/azure_control_plane.sh": ScriptFixture(
        env={
            "IMAGE_TAG": "abcdef0",
            "TR_CLOUD_BAKE_OVERRIDE": "deploy-script harness isolation",
        },
        home_files={
            # Credential-shaped inputs the script requires. Fake values in a
            # temp $HOME; nothing here is or resembles a real token.
            ".quill-secrets/trustedrouter-observer-internal-token": "harness-fake-observer\n",
            ".quill-secrets/trustedrouter-synthetic-monitor-api-key": "harness-fake-monitor\n",
        },
        responses=(
            (
                r"vm list-ip-addresses.*tr-azure-clickhouse-1",
                "10.61.3.4",
            ),
            (
                r"keyvault secret show.*tr-azure-clickhouse-read-password.*--query id",
                "https://trquillkv.vault.azure.net/secrets/"
                "tr-azure-clickhouse-read-password/harness-version",
            ),
            (
                r"identity show.*tr-azure-clickhouse-identity.*--query id",
                "/subscriptions/harness/resourceGroups/tr-azure/providers/"
                "Microsoft.ManagedIdentity/userAssignedIdentities/"
                "tr-azure-clickhouse-identity",
            ),
            (r"acr build|acr import", "harness"),
            (r"--query .?loginServer", "trazureuaenorthacr.azurecr.io"),
            (r"--query .?fullyQualifiedDomainName", "tr-azure-pg.postgres.database.azure.com"),
            (r"activeRevisionsMode", "Single"),
            # Azure owns paid synthetic/remediation loops in-process until an
            # external job is explicitly approved, so it must be a singleton.
            (r"template\.scale\.maxReplicas", "1"),
            (r"concurrentRequests", "10"),
            (r"--query .?properties\.configuration\.ingress\.fqdn", "tr-azure.example.net"),
            # It asserts the COUNT of tr_* tables, not psql's exit code.
            (r"information_schema\.tables", "9"),
        ),
        # The only thing this script does after the gate is the EXIT trap it
        # armed to remove the temporary Postgres firewall rule it opened to
        # apply the schema. Cleanup, not provisioning.
        cleanup_after_gate=(
            r"firewall-rule delete",
            r"gcloud storage buckets describe gs://tr-deploy-mutex-quill-cloud-proxy --format=json",
            r"gcloud storage objects describe gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json .*",
            r"gcloud storage cp gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json#[0-9]+ .*",
            r"gcloud storage cp .*/state[.]json gs://tr-deploy-mutex-quill-cloud-proxy/locks/trusted-router-production[.]json --if-generation-match=[0-9]+",
        ),
    ),
    "scripts/deploy/azure_canary_app.sh": ScriptFixture(
        responses=(
            (r"openssl rand -hex 32", "a" * 64),
            (r"secret-name attribution-cookie-secret", "a" * 64),
            (r"TR_GOOGLE_OAUTH_LOGIN_AVAILABLE.*value", "false"),
            (r"TR_GITHUB_OAUTH_LOGIN_AVAILABLE.*value", "false"),
            (r"TR_WALLET_LOGIN_AVAILABLE.*value", "false"),
            (r"activeRevisionsMode", "Single"),
            (r"template\.scale\.maxReplicas", "2"),
            (r"concurrentRequests", "10"),
            (
                r"--query .?properties\.configuration\.ingress\.fqdn",
                "tr-canary.example.net",
            ),
        ),
    ),
    "scripts/deploy/synthetic.sh": ScriptFixture(
        env={"TR_BILLING_SERVICE": "trusted-router-billing"},
        failures=(*_RETIRED_SOAK_ABSENT, r"secrets describe trustedrouter-async-settle-shadow-probe-api-key"),
        responses=(
            (
                r"run services describe trusted-router-billing.*--format=json",
                _SYNTHETIC_INGEST_SERVICE_JSON,
            ),
            (
                r"dns managed-zones describe trusted-router-private-run-app --format=json",
                '{"dnsName":"run.app.","visibility":"private",'
                '"privateVisibilityConfig":{"networks":['
                '{"networkUrl":"projects/quill-cloud-proxy/global/networks/default"}]}}',
            ),
        ),
    ),
    "scripts/deploy/rollout_preflight.sh": ScriptFixture(
        env={
            "HARNESS_PUBLIC_SURFACE_SMOKE": "1",
        },
        responses=(
            (r"projects describe.*projectNumber", "44325983244"),
            (
                r"secrets list --format=value\(name\)",
                "\n".join(DEPLOY_ADDRESS_SECRETS.values()),
            ),
            (
                r"secrets versions describe latest --secret=("
                + "|".join(DEPLOY_ADDRESS_SECRETS.values())
                + r") --format=value\(state\)",
                "ENABLED",
            ),
            (
                r"run revisions describe trusted-router-active .*--format=json",
                _ROLLOUT_ACTIVE_REVISION_JSON,
            ),
        ),
    ),
    "scripts/deploy/synthetic_image_refresh.sh": ScriptFixture(
        env={
            "IMAGE": (
                "us-central1-docker.pkg.dev/quill-cloud-proxy/"
                "trusted-router/trusted-router:harness"
            ),
            "SHA": "1234567890abcdef",
        },
        failures=(*_RETIRED_SOAK_ABSENT, r"run jobs describe trusted-router-async-settle-shadow-probe-"),
        responses=(
            (r"run jobs describe .*--format=json", _SYNTHETIC_COMBINED_JOB_JSON),
        ),
    ),
}


@dataclass
class HarnessRun:
    """One execution: what it exited with, and every command it ran, in order."""

    returncode: int
    stdout: str
    stderr: str
    calls: list[list[str]]
    public_ingress_state: dict[str, str]
    #: The combined service's ingress per region a deploy wrote during the run.
    rollout_ingress_state: dict[str, str] = field(default_factory=dict)
    #: The public revision each region serves at the end of the run.
    public_serving_state: dict[str, str] = field(default_factory=dict)

    @property
    def verifier_calls(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "verify_cloud_complete.sh"]

    def gate_ran_for(self, cloud: str) -> bool:
        return any(call[1:] == [cloud] for call in self.verifier_calls)

    def cloud_cli_calls_after_the_gate(self, allowed: tuple[str, ...] = ()) -> list[list[str]]:
        """Provisioning commands issued AFTER the gate answered.

        The old text check enforced "the verifier is in the last N lines" as a
        proxy for "it is the last thing the script does". This is that property
        measured instead of guessed: a gate that passes and is then followed by
        more cloud mutations checked a cloud that did not exist yet.

        ``allowed`` is for EXIT-trap cleanup, which genuinely runs last and is
        not provisioning.
        """
        cloud_clis = {"aws", "az", "gcloud", "gc", "docker", "ssh", "scp", "clickhouse-client"}
        patterns = [re.compile(pattern) for pattern in allowed]
        seen_gate = False
        after: list[list[str]] = []
        for call in self.calls:
            if call[0] == "verify_cloud_complete.sh":
                seen_gate = True
                continue
            if not seen_gate or call[0] not in cloud_clis:
                continue
            joined = " ".join(call)
            if any(pattern.search(joined) for pattern in patterns):
                continue
            after.append(call)
        return after


def harness_timeout_scale() -> float:
    """``HARNESS_TIMEOUT_SCALE`` from the invoking environment: a finite,
    positive multiplier for every deploy-script subprocess budget. It defaults
    to 1; loaded runs (a parallel full suite, a tombstone sweep) opt into more."""
    scale = float(os.environ.get("HARNESS_TIMEOUT_SCALE", "1"))
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("HARNESS_TIMEOUT_SCALE must be finite and positive")
    return scale


class DeployScriptHarness:
    """A throwaway checkout, a stub PATH, and one recorded run per invocation."""

    def __init__(self, root: Path, *, terminal_route_enabled: bool = BASELINE_TERMINAL_ROUTE_ENABLED) -> None:
        self.root = root
        self.mirror = root / "repo"
        self.bin = root / "bin"
        self._runs = 0
        self._build_mirror()
        # The harness does not apply Terraform. Give its subprocess renderers
        # their own local, even if the repository's committed value is invalid.
        (self.mirror / "infra/control_terminal_backend.tf").write_text(
            "locals {\n  terminal_c1_route_enabled = " + str(terminal_route_enabled).lower() + "\n}\n")
        self._build_bin()

    def _build_mirror(self) -> None:
        self.mirror.mkdir(parents=True)
        for name in MIRRORED:
            shutil.copytree(
                REPO_ROOT / name, self.mirror / name, ignore=_IGNORED, symlinks=True
            )
        for name in ("pyproject.toml",):
            if (REPO_ROOT / name).is_file():
                shutil.copy(REPO_ROOT / name, self.mirror / name)
        verifier = self.mirror / "scripts" / "deploy" / "verify_cloud_complete.sh"
        verifier.write_text(_VERIFIER_STUB)
        verifier.chmod(0o755)
        # Only replace network health evidence; execute the real CAS/state
        # machine and shell scope handling against the fake cloud CLI.
        coordinator = self.mirror / "scripts/deploy/cloud_rollout.py"
        coordinator.write_text(coordinator.read_text().replace(
            'if __name__ == "__main__":',
            # Every read of the clouds is faked: their health and their release evidence.
            'probe_cloud = lambda cloud: "a" * 40\n'
            'observed_releases = lambda cloud: ["a" * 40]\nif __name__ == "__main__":',
        ))

    def _build_bin(self) -> None:
        self.bin.mkdir(parents=True)
        for name in STUBBED_COMMANDS:
            stub = self.bin / name
            stub.write_text(_STUB)
            stub.chmod(0o755)
        # Deploy helpers use datetime.UTC, so bind python3 to the interpreter
        # running this suite instead of macOS's legacy Xcode Python 3.9.
        (self.bin / "python3").symlink_to(sys.executable)
        for directory in ("/bin", "/usr/bin"):
            source = Path(directory)
            if not source.is_dir():
                continue
            for entry in source.iterdir():
                if entry.name in STUBBED_COMMANDS or (self.bin / entry.name).exists():
                    continue
                try:
                    (self.bin / entry.name).symlink_to(entry)
                except OSError:  # pragma: no cover - unusual filesystems
                    continue
        # GitHub's Linux image places jq in /usr/bin. Homebrew and Conda do not,
        # so preserve the same real-local-utility behavior on macOS when jq is
        # available elsewhere on the invoking PATH.
        jq = shutil.which("jq")
        if jq is not None and not (self.bin / "jq").exists():
            (self.bin / "jq").symlink_to(jq)

    def write_script(self, relative: str, text: str) -> str:
        """Add a script to the mirrored checkout, for saboteur cases.

        Used to demonstrate that the two assertions catch the shapes the old
        text check let through — a printed instruction, a commented-out call, a
        swallowed exit status — rather than only asserting they would.
        """
        target = self.mirror / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        target.chmod(0o755)
        return relative

    def run(
        self,
        script: str,
        *,
        args: tuple[str, ...] = (),
        extra_env: dict[str, str] | None = None,
        verifier_rc: int = 0,
        timeout: int = 120,
        omit_env: tuple[str, ...] = (),
    ) -> HarnessRun:
        """Run one script. ``omit_env`` drops fixture variables for this run.

        ``omit_env`` exists for one question, and it is a question worth being
        able to ask: a fixture supplies the environment an operator would type,
        so a property that holds only BECAUSE the fixture supplied something is
        a property that does not hold on a first run. See
        ``test_the_gate_status_survives_without_the_operator_attestation``.

        ``HARNESS_TIMEOUT_SCALE`` in the invoking environment multiplies every
        subprocess budget (default 120 seconds, or the caller's override); see
        ``harness_timeout_scale``. The ECS fixture applies it itself.
        """
        timeout_scale = harness_timeout_scale()
        fixture = SCRIPT_FIXTURES.get(script, ScriptFixture())
        self._runs += 1
        run_dir = self.root / f"run-{self._runs:03d}"
        if script == "scripts/deploy/aws_ecs_control_plane.sh":
            # Reuse the regional rollback fixture. Its cloud/bake prerequisites
            # are simulated; the real shared completeness library and caller
            # execute against a recording verifier returning the chosen code.
            from .test_aws_ecs_release import run_ecs_fixture

            if args or omit_env:
                raise ValueError("ECS fixture does not accept arguments or omitted environment")
            result, calls = run_ecs_fixture(
                run_dir, source_root=self.mirror, verifier_rc=verifier_rc,
                extra_env=extra_env, timeout=timeout,
            )
            return HarnessRun(result.returncode, result.stdout, result.stderr, calls, {})
        home = run_dir / "home"
        tmp = run_dir / "tmp"
        home.mkdir(parents=True)
        tmp.mkdir(parents=True)
        for relative, contents in fixture.home_files.items():
            target = home / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(contents)

        argv_log = run_dir / "argv.log"
        argv_log.write_text("")
        fixtures_file = run_dir / "fixtures.tsv"
        fixtures_file.write_text(
            "".join(
                f"{pattern}\t{base64.b64encode(reply.encode()).decode('ascii')}\n"
                for pattern, reply in fixture.responses
            )
        )
        failures_file = run_dir / "failures.txt"
        failures_file.write_text("".join(f"{pattern}\n" for pattern in fixture.failures))
        public_ingress_state = run_dir / "public-ingress.json"
        initial_public_ingress = (extra_env or {}).get(
            "HARNESS_PUBLIC_INITIAL_INGRESS", "internal-and-cloud-load-balancing"
        )
        public_ingress_state.write_text(
            json.dumps(
                {
                    region: initial_public_ingress
                    for region in (
                        "us-central1",
                        "us-east4",
                        "europe-west4",
                        "southamerica-east1",
                    )
                },
                sort_keys=True,
            )
            + "\n"
        )
        internal_ingress_state = run_dir / "internal-ingress.json"
        initial_internal_ingress = (extra_env or {}).get(
            "HARNESS_INTERNAL_INITIAL_INGRESS",
            "internal-and-cloud-load-balancing",
        )
        internal_ingress_state.write_text(
            json.dumps(
                {
                    region: initial_internal_ingress
                    for region in (
                        "us-central1",
                        "us-east4",
                        "europe-west4",
                        "southamerica-east1",
                    )
                },
                sort_keys=True,
            )
            + "\n"
        )
        rollout_ingress_dir = run_dir / "rollout-ingress"
        rollout_ingress_dir.mkdir()
        probe_tag_state_dir = run_dir / "probe-tags"
        probe_tag_state_dir.mkdir()
        internal_probe_tag_state_dir = run_dir / "internal-probe-tags"
        internal_probe_tag_state_dir.mkdir()
        initial_probe_region = (extra_env or {}).get(
            "HARNESS_PUBLIC_INITIAL_PROBE_TAG_REGION"
        )
        if initial_probe_region:
            (probe_tag_state_dir / initial_probe_region).write_text(
                "trusted-router-public-candidate-" + initial_probe_region + "\n"
            )
        probe_tag_remove_failures = run_dir / "probe-tag-remove-failures"
        probe_tag_remove_failures.write_text(
            f"{(extra_env or {}).get('HARNESS_PROBE_TAG_REMOVE_FAILURES', '0')}\n"
        )
        public_serving_dir = run_dir / "public-serving"
        public_serving_dir.mkdir()
        public_candidate_pending = run_dir / "public-candidate-pending-reads"
        public_candidate_pending.write_text(
            f"{(extra_env or {}).get('HARNESS_PUBLIC_CANDIDATE_PENDING_READS', '0')}\n"
        )
        cloud_run_traffic_state = run_dir / "cloud-run-traffic.json"
        cloud_run_traffic: dict[str, list[dict[str, object]]] = {}
        raw_cloud_run_traffic = (extra_env or {}).get(
            "HARNESS_CLOUD_RUN_TRAFFIC",
            fixture.env.get("HARNESS_CLOUD_RUN_TRAFFIC", ""),
        )
        for region_entry in raw_cloud_run_traffic.split(";"):
            if not region_entry:
                continue
            region, separator, raw_traffic = region_entry.partition("=")
            if not separator:
                raise ValueError(
                    "HARNESS_CLOUD_RUN_TRAFFIC entries must be REGION=REVISION:PERCENT"
                )
            traffic: list[dict[str, object]] = []
            for traffic_entry in raw_traffic.split(","):
                revision, separator, percent = traffic_entry.rpartition(":")
                if not separator:
                    raise ValueError(
                        "HARNESS_CLOUD_RUN_TRAFFIC splits must be REVISION:PERCENT"
                    )
                traffic.append(
                    {"revisionName": revision, "percent": int(percent)}
                )
            cloud_run_traffic[region] = traffic
        cloud_run_traffic_state.write_text(
            json.dumps(cloud_run_traffic, sort_keys=True) + "\n"
        )

        trust_fixture = self.root / "trust-release.json"
        if not trust_fixture.exists():
            trust_fixture.write_text(
                '{"source_commit": "harness-trust-commit", '
                '"image_reference": "harness.invalid/trusted-router:harness", '
                '"image_digest": "sha256:%s"}' % ("0" * 64),
                encoding="utf-8",
            )
        env = {
            "PATH": str(self.bin),
            "HOME": str(home),
            "TMPDIR": str(tmp),
            "LANG": "C",
            # The mirror has no .git, and git's repository discovery walks UP
            # from there. Under a system-temp basetemp it finds nothing and the
            # scripts take their "not a git repository" branches. Under
            # `pytest --basetemp=.pytest-tmp` from the repo root it found the
            # developer's real checkout and `cloud_bake_gate.sh` fetched from
            # its origin -- over SSH through the stub `ssh`, which does not
            # speak the git protocol, so git and the stub deadlocked until the
            # timeout and were left orphaned. Git never climbs past this root.
            "GIT_CEILING_DIRECTORIES": str(self.root.resolve()),
            # rollout.sh's TRUST_FILE default is an operator-laptop path
            # (_lib.sh): present on that machine, absent on CI, where the
            # fallback curl hits the stub and returns a bare status code
            # that json-parses to an int. Pin a harness-owned fixture so
            # the test is identical on every machine.
            "TRUST_FILE": str(trust_fixture),
            "TRUST_FILE_URL": "",
            "HARNESS_ARGV_LOG": str(argv_log),
            "HARNESS_FIXTURES": str(fixtures_file),
            "HARNESS_FAILURES": str(failures_file),
            "HARNESS_URL_MAP_STATE": str(self.root / "url-map-state.json"),
            "HARNESS_URL_MAP_PENDING_STATE": str(
                self.root / "url-map-pending-state.json"
            ),
            "HARNESS_URL_MAP_PENDING_READS_STATE": str(
                self.root / "url-map-pending-reads.txt"
            ),
            "HARNESS_URL_MAP_NAME": "trusted-router-control-map",
            "HARNESS_PUBLIC_INGRESS_STATE": str(public_ingress_state),
            # The serving public revision: a companion revision (untrusted)
            # when the run starts at ingress `all`, else a routed one.
            "HARNESS_PUBLIC_ACTIVE_MODE": (extra_env or {}).get(
                "HARNESS_PUBLIC_ACTIVE_MODE",
                "untrusted" if initial_public_ingress == "all" else "edge_header",
            ),
            "HARNESS_INTERNAL_INGRESS_STATE": str(internal_ingress_state),
            "HARNESS_ROLLOUT_INGRESS_DIR": str(rollout_ingress_dir),
            "HARNESS_PROBE_TAG_STATE_DIR": str(probe_tag_state_dir),
            "HARNESS_INTERNAL_PROBE_TAG_STATE_DIR": str(
                internal_probe_tag_state_dir
            ),
            "HARNESS_PROBE_TAG_REMOVE_FAILURES_STATE": str(
                probe_tag_remove_failures
            ),
            "HARNESS_PUBLIC_SERVING_DIR": str(public_serving_dir),
            "HARNESS_PUBLIC_CANDIDATE_PENDING_STATE": str(public_candidate_pending),
            "HARNESS_CLOUD_RUN_TRAFFIC_STATE": str(cloud_run_traffic_state),
            "HARNESS_DEPLOY_MUTEX_STATE": str(run_dir / "deploy-mutex.json"),
            "HARNESS_VERIFIER_RC": str(verifier_rc),
            "TR_CLOUD_DEPLOY_MODE": "promote",
            **{k: v for k, v in fixture.env.items() if k not in omit_env},
        }
        for key in omit_env:
            env.pop(key, None)
        env.update(extra_env or {})

        if env.get("TR_DEPLOY_MUTEX_OPERATION"):
            # These callers inherit an outer workflow reservation.
            cloud = env.get("TR_DEPLOY_MUTEX_CLOUD", "gcp")
            env["TR_DEPLOY_MUTEX_OPERATION"] = "a" * 32
            lease = {"cloud": cloud, "operation_id": "a" * 32, "owner": "harness",
                     "state": "active", "created_at": 1, "expires_at": 9_999_999_999}
            Path(env["HARNESS_DEPLOY_MUTEX_STATE"]).write_text(json.dumps({
                "schema_version": 2, "leases": {cloud: lease},
                "holdback": {"cloud": "aws" if cloud != "aws" else "azure", "release": "a" * 40},
            }))
            Path(env["HARNESS_DEPLOY_MUTEX_STATE"] + ".generation").write_text("1")

        proc = subprocess.run(  # noqa: S603 - fixed argv, stub PATH, repo-local script
            ["bash", str(self.mirror / script), *args],  # noqa: S607
            capture_output=True,
            text=True,
            env=env,
            cwd=str(self.mirror),
            timeout=timeout * timeout_scale,
            # So a stub draining stdin sees EOF at once unless it is genuinely
            # downstream of a pipe.
            stdin=subprocess.DEVNULL,
        )
        calls = [
            line.split("\t")
            for line in argv_log.read_text().splitlines()
            if line.strip()
        ]
        return HarnessRun(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            calls,
            json.loads(public_ingress_state.read_text()),
            {
                path.name: path.read_text().strip()
                for path in sorted(rollout_ingress_dir.iterdir())
                if "." not in path.name
            },
            {
                region: (
                    (public_serving_dir / region).read_text().strip()
                    if (public_serving_dir / region).is_file()
                    else "trusted-router-public-active"
                )
                for region in ("us-central1", "us-east4", "europe-west4", "southamerica-east1")
            },
        )


def summarise(run: HarnessRun) -> str:
    """A failure message that says where the script actually stopped."""
    tail = "\n".join(run.stderr.splitlines()[-12:])
    return (
        f"exit={run.returncode}\n"
        f"commands={json.dumps([c[0] for c in run.calls][-12:])}\n"
        f"stderr tail:\n{tail}"
    )


assert os.name == "posix", "the deploy-script harness needs a POSIX shell"
