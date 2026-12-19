"""Abuse tripwires: detect-and-alert checks for stolen-payment top-up rings.

Alert only by default: each finding is an ops alert (log + Sentry issue) that
names the workspace ids and the signals that fired, so an operator can review
it and latch with ``POST /internal/admin/workspaces/{id}/abuse`` when it is
real. The one exception is opt-in: with ``abuse_tripwire_auto_latch_linked``
on, a funded shared session that already holds an abuse-latched workspace
latches its unpaused siblings (``latch_linked_workspaces``). Off, the
``linked_to_latched`` alert only names them.

Primary signals (each one alone raises an alert):

* ``shared_session``: one client ``session_id`` seen in two or more distinct
  workspaces within ``SHARED_SESSION_WINDOW``, at least one of them funded
  (a top-up on record, or over ``FUNDED_MIN_WORKSPACE_SPEND`` of Credits spend
  in the window). An operator hopping between freshly funded accounts carries
  the same conversation along.
* ``starter_credit_farm``: the same shared session, in
  ``STARTER_CREDIT_FARM_MIN_WORKSPACES`` or more workspaces, where none is
  funded. One client conversation walks through fresh accounts one after
  another, spending each signup credit and moving on. A different abuse with
  a different remedy (the signup gate), so it is its own Sentry issue and
  never dilutes the payment-ring one.
* ``linked_to_latched``: a funded shared session, over the longer
  ``LINKED_LOOKBACK_WINDOW``, where one workspace is abuse-latched and another
  is still unpaused. A dispute often arrives weeks after the accounts last
  overlapped, so the pause is what makes the earlier link worth reading. It
  alerts once per (session, unpaused workspace), however often the session was
  reported before the pause.

Corroborated signal (alerts only alongside a risk signal):

* ``single_model_concentration``: at least ``CONCENTRATION_MIN_SHARE`` of a
  workspace's Credits spend on one model, over ``CONCENTRATION_MIN_SPEND``,
  within ``CONCENTRATION_WINDOW`` of its first top-up. ``models_used_1`` is
  reported alongside when exactly one model was used. Many ordinary customers
  use a single model, so concentration alone never alerts: it raises its own
  finding only when the workspace is also in a shared session or carries a
  risk context signal (``RISK_CONTEXT_SIGNALS``). A concentrated workspace in
  a shared session is also marked as such in that session's alert.

Context signals (reported with a finding, never alerting on their own):

* ``new_github_account`` (risk): the signup's GitHub account was under
  ``NEW_GITHUB_ACCOUNT_AGE`` old when the TrustedRouter account was created.
* ``paypal_payer_mismatch`` (risk): a first-week account whose PayPal payer
  email differed from the account email (stored as a boolean only).
* ``models_used_1``: exactly one model used (with a concentration finding).
* ``already_paused``: the workspace is already billing-paused.
* ``abuse_latched``: the workspace is already abuse-latched.

One sweep runs per hour across every replica, piggybacking on the synthetic
monitor tick. Each finding alerts once: per workspace in a shared session (so a
workspace that joins, or replaces another, is news and one that leaves is not),
per unpaused workspace linked to a latched one, and per concentrated workspace. A concentrated
workspace without a risk signal is not claimed, so it alerts on the first
sweep that sees it corroborated.

Sentry groups by signal type, not by session or workspace: every finding of
one type is an event in that type's single issue (``ALERT_FINGERPRINTS``). The
event message and tags carry the workspace ids, session digest and signals.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import logging
import math
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any, Protocol

from trusted_router.config import Settings
from trusted_router.money import MAX_SIGNUP_CREDIT_EVER_MICRODOLLARS
from trusted_router.safe_logging import safe_log
from trusted_router.synthetic.alerts import ops_alert
from trusted_router.typed_balance import live_credit_summary

log = logging.getLogger(__name__)

SHARED_SESSION_WINDOW = dt.timedelta(days=7)
SHARED_SESSION_MIN_WORKSPACES = 2
# Unfunded accounts on one conversation before it is a farm worth a person's
# time. Two with no more than free credit each have cents at stake and leave
# nothing to decide, so they are logged (``_only_free_credit``). This is a limit
# on what is worth an alert, not proof that neither ever paid.
STARTER_CREDIT_FARM_MIN_WORKSPACES = 3
# How far back a pause looks for workspaces that shared a session with it.
LINKED_LOOKBACK_WINDOW = dt.timedelta(days=30)
# Sessions the lookback takes, newest first. Far past real volume (tens a
# month): one left out here is never looked at, whatever the rotation below.
LINKED_LOOKBACK_QUERY_LIMIT = 5_000
# Workspaces the lookback may read from the store in one sweep. Primary-key
# reads, but the sweep must stay bounded whatever arrives.
LINKED_LOOKBACK_MAX_WORKSPACES = 500
# The sweep rides the synthetic monitor's request, so a slow store must not let
# the lookback hold it. Sessions not reached are read on a later sweep.
LINKED_LOOKBACK_MAX_SECONDS = 8.0
_clock = time.monotonic
# A workspace that spent more than this in the window paid for it: the
# ordinary starter grant and the social campaign maximum are both below it.
FUNDED_MIN_WORKSPACE_SPEND_MICRODOLLARS = 1_000_000  # 1 USD
CONCENTRATION_WINDOW = dt.timedelta(days=7)
CONCENTRATION_MIN_SHARE_BASIS_POINTS = 9_500  # 95 %
CONCENTRATION_MIN_SPEND_MICRODOLLARS = 5_000_000  # 5 USD
NEW_GITHUB_ACCOUNT_AGE = dt.timedelta(hours=24)
# Context signals that corroborate a single-model concentration finding.
# ``already_paused`` and ``abuse_latched`` are state, not risk (and a paused
# workspace is skipped before this matters).
RISK_CONTEXT_SIGNALS = frozenset({"new_github_account", "paypal_payer_mismatch"})
FIRST_WEEK = dt.timedelta(days=7)
QUERY_LIMIT = 500
# Findings of one signal share a Sentry fingerprint, and the process floodgate
# ships three events per fingerprint in a rolling hour (Settings.
# sentry_floodgate_max_events_per_fingerprint). Two sweeps can fall inside one
# such hour, so one each is what always fits. The rest stay unclaimed and go
# out on later sweeps, instead of being claimed and then dropped.
MAX_ALERTS_PER_SIGNAL = 1
# How many waiting findings the deferred alert names; the log has them all.
MAX_DEFERRED_NAMED = 20
# Findings that may fail on the store before the sweep gives up for the hour.
MAX_FAILED_FINDINGS = 5
# How many departed members a session may have lost since a count claim and
# still be recognised as reported. Each is one read per session, once.
COUNT_CLAIM_LOOKAHEAD = 4

SWEEP_CLAIM_SOURCE = "abuse-tripwire-sweep"
ALERT_CLAIM_SOURCE = "abuse-tripwire-alert"

# One Sentry issue per signal type. Findings are distinct events inside it.
ALERT_FINGERPRINTS: dict[str, list[str]] = {
    signal: ["abuse-tripwire", signal]
    for signal in (
        "shared_session",
        "starter_credit_farm",
        "linked_to_latched",
        "single_model_concentration",
        "linked_latch",
        "deferred",
    )
}


class TripwireReader(Protocol):
    def shared_client_sessions(
        self, *, start_at: str, min_workspaces: int, limit: int,
    ) -> list[dict[str, Any]]: ...

    def concentrated_model_spend(
        self, *, start_at: str, min_total_microdollars: int, min_share_basis_points: int, limit: int,
    ) -> list[dict[str, Any]]: ...


@dataclasses.dataclass(frozen=True)
class WorkspaceContext:
    """What the store says about one workspace, for review context."""

    workspace_id: str
    created_at: dt.datetime | None = None
    first_topup_at: dt.datetime | None = None
    billing_paused: bool = False
    abuse_latched: bool = False
    new_github_account: bool = False
    paypal_payer_mismatch: bool | None = None

    @property
    def funded(self) -> bool:
        return self.first_topup_at is not None

    def context_signals(self, now: dt.datetime) -> list[str]:
        signals: list[str] = []
        if self.new_github_account:
            signals.append("new_github_account")
        first_week = self.created_at is not None and now - self.created_at <= FIRST_WEEK
        if self.paypal_payer_mismatch and first_week:
            signals.append("paypal_payer_mismatch")
        if self.billing_paused:
            signals.append("already_paused")
        if self.abuse_latched:
            signals.append("abuse_latched")
        return signals


@dataclasses.dataclass(frozen=True)
class Finding:
    claim_key: str
    message: str
    fingerprint: list[str]
    tags: dict[str, str]
    workspace_ids: tuple[str, ...]
    # Unpaused workspaces in a funded ring that already holds an abuse-latched
    # workspace: the ones ``auto_latch_linked`` latches (or names as would_latch).
    latch_candidates: tuple[str, ...] = ()
    # The finding is news when any of these is unclaimed. Empty: claim_key alone.
    # With them, claim_key names this exact set, so an unchanged one costs one read.
    claims: tuple[str, ...] = ()
    # Claimed along with it without being news of their own.
    covers: tuple[str, ...] = ()


def parse_time(value: Any) -> dt.datetime | None:
    """A timezone-aware UTC datetime, or None for anything unparseable."""
    if isinstance(value, dt.datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            return None
    else:
        return None
    return parsed.replace(tzinfo=dt.UTC) if parsed.tzinfo is None else parsed.astimezone(dt.UTC)


def github_account_was_new(github_created_at: str | None, signed_up_at: str | dt.datetime | None) -> bool:
    """Whether the GitHub account was under NEW_GITHUB_ACCOUNT_AGE old at signup.

    Unknown times are not "new": the GitHub profile may simply omit them.
    """
    github_created = parse_time(github_created_at)
    signed_up = parse_time(signed_up_at)
    if github_created is None or signed_up is None:
        return False
    return signed_up - github_created < NEW_GITHUB_ACCOUNT_AGE


def store_workspace_context(store: Any, workspace_id: str) -> WorkspaceContext:
    """Primary-key reads only: the workspace, its owner, its acquisition record."""
    workspace = store.get_workspace(workspace_id)
    if workspace is None:
        return WorkspaceContext(workspace_id=workspace_id)
    owner = store.get_user(workspace.owner_user_id) if workspace.owner_user_id else None
    attribution = None
    try:
        attribution = store.get_acquisition_attribution(workspace_id)
    except Exception:  # noqa: BLE001 - context is best effort
        log.warning("abuse_tripwire.attribution_read_failed", exc_info=True)
    return WorkspaceContext(
        workspace_id=workspace_id,
        created_at=parse_time(workspace.created_at),
        first_topup_at=parse_time(getattr(attribution, "first_purchase_at", None)),
        billing_paused=bool(getattr(workspace, "billing_paused", False)),
        abuse_latched="abuse" in (getattr(workspace, "billing_pause_causes", None) or ()),
        new_github_account=(
            owner is not None
            and github_account_was_new(owner.github_account_created_at, owner.created_at)
        ),
        paypal_payer_mismatch=(
            None if owner is None or owner.paypal_payer_email_matches is None
            else not owner.paypal_payer_email_matches
        ),
    )


def _session_digest(session_id: str) -> str:
    # The raw client session id is the customer's; alerts carry a digest that
    # still joins every workspace sharing it.
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


def _app(value: Any) -> str:
    text = str(value or "").strip()
    return (text[:64] or "none").replace(" ", "_")


def _describe(context: WorkspaceContext, extra: Iterable[str], now: dt.datetime) -> str:
    signals = [*extra, *context.context_signals(now)]
    return f"{context.workspace_id}[{','.join(signals) or '-'}]"


def evaluate_shared_sessions(
    rows: Iterable[Mapping[str, Any]],
    *,
    context: Callable[[str], WorkspaceContext],
    concentrated: set[str],
    now: dt.datetime,
) -> list[Finding]:
    findings: list[Finding] = []
    for row in rows:
        session_id = str(row.get("session_id") or "")
        workspace_ids = sorted({str(w) for w in row.get("workspace_ids") or [] if w})
        if not session_id or len(workspace_ids) < SHARED_SESSION_MIN_WORKSPACES:
            continue
        contexts = [context(workspace_id) for workspace_id in workspace_ids]
        if all(item.billing_paused for item in contexts):
            continue  # already latched: nothing left for an operator to do
        digest = _session_digest(session_id)
        signal = "shared_session" if _session_funded(row, contexts) else "starter_credit_farm"
        latch_candidates: tuple[str, ...] = ()
        if signal == "shared_session" and any(item.abuse_latched for item in contexts):
            latch_candidates = tuple(item.workspace_id for item in contexts if not item.billing_paused)
        app = _app(row.get("app"))
        described = " ".join(
            _describe(
                item,
                ["single_model_concentration"] if item.workspace_id in concentrated else [],
                now,
            )
            for item in contexts
        )
        findings.append(
            Finding(
                claim_key=_set_claim(digest, "members", workspace_ids),
                message=(
                    f"abuse.tripwire {signal} "
                    f"session={digest} workspaces={len(workspace_ids)} app={app} "
                    f"signals={signal} ws={described}"
                    + (f" linked_to_latched={','.join(latch_candidates)}" if latch_candidates else "")
                ),
                fingerprint=ALERT_FINGERPRINTS[signal],
                tags={
                    "tr_component": "abuse_tripwire",
                    "abuse_signal": signal,
                    "abuse_session": digest,
                    "abuse_workspaces": str(len(workspace_ids)),
                    "abuse_app": app,
                },
                workspace_ids=tuple(workspace_ids),
                latch_candidates=latch_candidates,
                # Per member, not per size: a workspace that replaces another
                # leaves the size alone and is still new, latchable news.
                claims=tuple(f"session:{digest}:ws:{workspace_id}" for workspace_id in workspace_ids),
            )
        )
    return findings


def _set_claim(digest: str, kind: str, workspace_ids: Iterable[str]) -> str:
    members = hashlib.sha256(",".join(workspace_ids).encode("utf-8")).hexdigest()[:16]
    return f"session:{digest}:{kind}:{members}"


def _count_claim(digest: str, workspaces: int) -> str:
    """What a session was claimed by before claims were per workspace."""
    return f"session:{digest}:{workspaces}"


def _migrated_claim(digest: str) -> str:
    """Set once a session's count claims have been looked up."""
    return f"session:{digest}:per-workspace"


def linked_findings(sessions: Iterable[Finding]) -> list[Finding]:
    """The funded shared sessions that tie an unpaused workspace to a latched one.

    Claimed apart from the session's members: the members are usually alerted
    long before the dispute that pauses one of them.
    """
    return [
        dataclasses.replace(
            finding,
            message=finding.message.replace(
                "abuse.tripwire shared_session", "abuse.tripwire linked_to_latched", 1,
            ),
            fingerprint=ALERT_FINGERPRINTS["linked_to_latched"],
            tags={**finding.tags, "abuse_signal": "linked_to_latched"},
            claim_key=_set_claim(finding.tags["abuse_session"], "links", finding.latch_candidates),
            claims=tuple(
                f"session:{finding.tags['abuse_session']}:linked:{item}" for item in finding.latch_candidates
            ),
            # This event names every member, so the same session does not also
            # alert as a plain shared one.
            covers=(finding.claim_key, *finding.claims),
        )
        for finding in sessions
        if finding.latch_candidates
    ]


LINKED_LATCH_OPERATOR = "system:abuse-tripwire"


def latch_linked_workspaces(store: Any, findings: Iterable[Finding], *, enabled: bool) -> list[str]:
    """Latch the unpaused members of funded rings that hold a latched workspace.

    Off by default: the alert names them as ``linked_to_latched`` either way.
    Idempotent per (session, workspace) abuse_ref, so an operator's clear is
    never undone by the next sweep. Returns the workspaces newly latched.
    """
    if not enabled:
        return []
    latched: list[str] = []
    for finding in findings:
        digest = finding.tags.get("abuse_session", "")
        for workspace_id in finding.latch_candidates:
            try:
                if store.record_workspace_abuse_and_demote(
                    workspace_id,
                    abuse_ref=f"tripwire-linked:{digest}:{workspace_id}",
                    operator_identity=LINKED_LATCH_OPERATOR,
                    reason="Shared client session with an abuse-latched funded workspace",
                ):
                    latched.append(workspace_id)
            except Exception:  # noqa: BLE001 - one failure must not stop the sweep
                log.warning("abuse_tripwire.linked_latch_failed", exc_info=True)
    if latched:
        ops_alert(
            f"abuse.tripwire linked_latch latched={','.join(latched)}",
            fingerprint=ALERT_FINGERPRINTS["linked_latch"],
            tags={"tr_component": "abuse_tripwire", "abuse_signal": "linked_latch"},
            claim_detail=",".join(latched),
        )
    return latched


def _session_funded(row: Mapping[str, Any], contexts: Iterable[WorkspaceContext]) -> bool:
    """Whether any workspace in the session paid: a top-up on record, or more
    Credits spend in the window than signup credit covers.

    A row without the spend column counts as funded, so a reader that cannot
    say keeps the payment-ring alert rather than hiding it.
    """
    if any(item.funded for item in contexts):
        return True
    spend = row.get("max_workspace_microdollars")
    if spend is None:
        return True
    try:
        return int(spend) > FUNDED_MIN_WORKSPACE_SPEND_MICRODOLLARS
    except (TypeError, ValueError):
        return True


def _only_free_credit(store: Any, workspace_ids: Iterable[str]) -> bool:
    """Whether the credit on each ledger, spent or not, is within free credit.

    ``_session_funded`` infers payment from acquisition records and spend, which
    can miss one. Unknown is False. So is a paused workspace: its credit may have
    been taken back, and a link to it is worth a look. The pause is read again,
    because this sweep may have just set it. The balances are read one after the
    other: credit moved between the two in those milliseconds can hide a pair,
    which is not worth a read across both.
    """
    for workspace_id in workspace_ids:
        try:
            workspace = store.get_workspace(workspace_id)
            if workspace is None or workspace.billing_paused:
                return False
            credit = live_credit_summary(workspace_id, store=store)
        except Exception:  # noqa: BLE001 - unknown, so the pair still alerts
            safe_log(log, logging.WARNING, "abuse_tripwire.credit_read_failed", exc_info=True)
            return False
        if credit is None or credit["total_credits"] > MAX_SIGNUP_CREDIT_EVER_MICRODOLLARS:
            return False
    return True


def evaluate_concentration(
    rows: Iterable[Mapping[str, Any]],
    *,
    context: Callable[[str], WorkspaceContext],
    shared: set[str],
    now: dt.datetime,
) -> list[Finding]:
    findings: list[Finding] = []
    for row in rows:
        workspace_id = str(row.get("workspace_id") or "")
        total = int(row.get("total_microdollars") or 0)
        top = int(row.get("top_model_microdollars") or 0)
        models = int(row.get("models") or 0)
        if not workspace_id or total < CONCENTRATION_MIN_SPEND_MICRODOLLARS:
            continue
        if top * 10_000 < total * CONCENTRATION_MIN_SHARE_BASIS_POINTS:
            continue
        item = context(workspace_id)
        if item.billing_paused:
            continue
        # Within the first window after the first top-up. With no purchase on
        # record (privacy opt-out drops the acquisition record), the workspace
        # creation time stands in: it can only be earlier than any top-up.
        anchor = item.first_topup_at or item.created_at
        if anchor is None or now - anchor > CONCENTRATION_WINDOW:
            continue
        corroborating = ["shared_session"] if workspace_id in shared else []
        context_signals = item.context_signals(now)
        corroborating += [signal for signal in context_signals if signal in RISK_CONTEXT_SIGNALS]
        if not corroborating:
            continue  # one model alone is ordinary customer behaviour
        signals = [
            "single_model_concentration",
            *(["models_used_1"] if models == 1 else []),
            *(["shared_session"] if workspace_id in shared else []),
            *context_signals,
        ]
        findings.append(
            Finding(
                claim_key=f"concentration:{workspace_id}",
                message=(
                    "abuse.tripwire single_model_concentration "
                    f"workspace={workspace_id} signals={','.join(signals)} "
                    f"share={top / total:.3f} models={models} spend_usd={total / 1_000_000:.2f} "
                    f"top_model={row.get('top_model') or 'unknown'} app={_app(row.get('app'))} "
                    f"days_since_first_topup={(now - anchor).total_seconds() / 86_400:.1f}"
                ),
                fingerprint=ALERT_FINGERPRINTS["single_model_concentration"],
                tags={
                    "tr_component": "abuse_tripwire",
                    "abuse_signal": "single_model_concentration",
                    "workspace_id": workspace_id,
                },
                workspace_ids=(workspace_id,),
            )
        )
    return findings


def run_tripwire_sweep(
    reader: TripwireReader,
    store: Any,
    *,
    now: dt.datetime | None = None,
    emit: Callable[[Finding], bool] | None = None,
    auto_latch_linked: bool = False,
) -> list[Finding]:
    """Evaluate both tripwires once; emit each finding at most once.

    Returns the findings that were emitted this sweep.
    """
    current = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    session_rows = reader.shared_client_sessions(
        start_at=(current - SHARED_SESSION_WINDOW).isoformat(),
        min_workspaces=SHARED_SESSION_MIN_WORKSPACES,
        limit=QUERY_LIMIT,
    )
    concentration_rows = reader.concentrated_model_spend(
        start_at=(current - CONCENTRATION_WINDOW).isoformat(),
        min_total_microdollars=CONCENTRATION_MIN_SPEND_MICRODOLLARS,
        min_share_basis_points=CONCENTRATION_MIN_SHARE_BASIS_POINTS,
        limit=QUERY_LIMIT,
    )
    cache: dict[str, WorkspaceContext] = {}

    def context(workspace_id: str) -> WorkspaceContext:
        if workspace_id not in cache:
            cache[workspace_id] = store_workspace_context(store, workspace_id)
        return cache[workspace_id]

    shared = {str(w) for row in session_rows for w in row.get("workspace_ids") or [] if w}
    concentration = evaluate_concentration(concentration_rows, context=context, shared=shared, now=current)
    concentrated = {finding.workspace_ids[0] for finding in concentration}
    sessions = evaluate_shared_sessions(session_rows, context=context, concentrated=concentrated, now=current)
    rings = [finding for finding in sessions if finding.tags["abuse_signal"] == "shared_session"]
    farms = [finding for finding in sessions if finding.tags["abuse_signal"] != "shared_session"]
    # Only the short window latches automatically; the lookback is for a person.
    latch_linked_workspaces(store, rings, enabled=auto_latch_linked)
    # The long window first: its event names at least as much of the session. The
    # short window's own links follow, so nothing in the lookback can hide them.
    linked = [
        *linked_findings(_lookback_sessions(reader, cache, context, concentrated, current)),
        *linked_findings(rings),
    ]
    findings = [*linked, *rings, *concentration, *farms]
    send = emit or _emit
    emitted: list[Finding] = []
    sent: dict[str, int] = {}
    deferred: list[Finding] = []
    handled: set[str] = set()  # sessions with a finding sent or deferred this sweep
    failed = 0
    for finding in findings:
        session = finding.tags.get("abuse_session")
        if session in handled:
            continue  # its link goes out first and names the members too
        signal = finding.tags["abuse_signal"]
        try:
            if not _is_news(store, finding):
                continue
            if (
                signal == "starter_credit_farm"
                and len(finding.workspace_ids) < STARTER_CREDIT_FARM_MIN_WORKSPACES
                and _only_free_credit(store, finding.workspace_ids)
            ):
                # After _is_news, which settles old count claims, and unclaimed:
                # one more account still alerts and names them all.
                safe_log(
                    log, logging.INFO, "abuse_tripwire.unfunded_pair session=%s ws=%s",
                    session, " ".join(finding.workspace_ids),
                )
                continue
            if sent.get(signal, 0) >= MAX_ALERTS_PER_SIGNAL:
                # Unclaimed, so a later hourly sweep picks these up.
                deferred.append(finding)
                if session:
                    handled.add(session)
                continue
            if not _claim(store, finding):
                continue  # another sweep claimed it first
        except Exception:  # noqa: BLE001 - one finding must not cost the others this hour
            log.warning("abuse_tripwire.finding_failed", exc_info=True)
            failed += 1
            if failed >= MAX_FAILED_FINDINGS:
                break
            continue
        if session:
            handled.add(session)
        # Sent before the rest is claimed: an instance stopped in between leaves
        # a possible repeat, not an alert that was claimed and never sent.
        if send(finding):
            sent[signal] = sent.get(signal, 0) + 1
            emitted.append(finding)
        _claim_parts(store, finding)
        _claim_by_count(store, finding)
    if deferred:
        _alert_deferred(deferred)
    log.info(
        "abuse_tripwire.sweep",
        extra={
            "shared_sessions": len(session_rows),
            "linked_sessions": len(linked),
            "concentration_candidates": len(concentration_rows),
            "emitted": len(emitted),
            "deferred": len(deferred),
            "failed": failed,
        },
    )
    return emitted


def _alert_deferred(findings: list[Finding]) -> None:
    """Names what is waiting: a window can close before its turn comes."""
    for finding in findings:
        log.warning("abuse_tripwire.deferred %s", finding.message)
    named = " ".join(
        f"{finding.tags['abuse_signal']}:{','.join(finding.latch_candidates or finding.workspace_ids)}"
        for finding in findings[:MAX_DEFERRED_NAMED]
    )
    ops_alert(
        f"abuse.tripwire deferred={len(findings)} findings past the per-signal cap; "
        f"next sweep continues waiting={named}",
        fingerprint=ALERT_FINGERPRINTS["deferred"],
        tags={"tr_component": "abuse_tripwire"},
    )


def _lookback_sessions(
    reader: TripwireReader,
    cache: Mapping[str, WorkspaceContext],
    context: Callable[[str], WorkspaceContext],
    concentrated: set[str],
    now: dt.datetime,
) -> list[Finding]:
    """Shared sessions over the long window, oldest first: those leave it soonest.

    Best effort: this hour is already claimed, so no failure here may cost the
    short-window checks. The next sweep reads the same window again.
    """
    findings: list[tuple[int, Finding]] = []
    budget = LINKED_LOOKBACK_MAX_WORKSPACES
    skipped = failed = 0
    try:
        rows = reader.shared_client_sessions(
            start_at=(now - LINKED_LOOKBACK_WINDOW).isoformat(),
            min_workspaces=SHARED_SESSION_MIN_WORKSPACES,
            limit=LINKED_LOOKBACK_QUERY_LIMIT,
        )
    except Exception:  # noqa: BLE001 - see above
        log.warning("abuse_tripwire.lookback_read_failed", exc_info=True)
        return []
    if len(rows) >= LINKED_LOOKBACK_QUERY_LIMIT:
        log.warning("abuse_tripwire.lookback_query_limit_reached", extra={"sessions": len(rows)})
    deadline = _clock() + LINKED_LOOKBACK_MAX_SECONDS  # for the store reads, however long the query took
    ordered = list(enumerate(rows[::-1]))  # the reader returns the newest first
    if ordered:
        # Start further along each hour, so a sweep that cannot read them all
        # still gives every session its turn.
        members = sum(len(row.get("workspace_ids") or []) for row in rows)
        step = max(1, len(rows) * budget // max(1, members))  # about what one sweep can read
        while math.gcd(step, len(ordered)) != 1:
            step += 1  # a shared factor would only ever visit some of the starts
        start = int(now.timestamp() // 3600) * step % len(ordered)
        ordered = [*ordered[start:], *ordered[:start]]
    for done, (age_rank, row) in enumerate(ordered):
        if _clock() > deadline:
            skipped += len(ordered) - done
            break
        reads = len({str(w) for w in row.get("workspace_ids") or [] if w} - cache.keys())
        if reads > budget:
            skipped += 1
            continue
        budget -= reads
        try:
            found = evaluate_shared_sessions([row], context=context, concentrated=concentrated, now=now)
            findings += [(age_rank, finding) for finding in found]
        except Exception:  # noqa: BLE001 - see above
            failed += 1
            log.warning("abuse_tripwire.lookback_session_failed", exc_info=True)
            if failed >= MAX_FAILED_FINDINGS:
                break
    if skipped or failed:
        log.warning("abuse_tripwire.lookback_incomplete", extra={"skipped": skipped, "failed": failed})
    return [finding for _, finding in sorted(findings, key=lambda item: item[0])]


def _is_news(store: Any, finding: Finding) -> bool:
    """Whether any part of the finding is unclaimed. Reads only, except for a
    session already reported under the count claims, which it settles."""

    def seen(key: str) -> bool:
        return bool(store.webhook_event_recorded(ALERT_CLAIM_SOURCE, key))

    if seen(finding.claim_key):
        return False
    if not finding.claims:
        return True
    if all(seen(key) for key in finding.claims):
        _record(store, finding.claim_key)
        return False
    if finding.tags["abuse_signal"] == "linked_to_latched":
        return True  # the count claims never said whether a link was named
    digest = finding.tags["abuse_session"]
    if seen(_migrated_claim(digest)):
        return True
    # First look at this session since claims became per workspace. An alert for
    # this many workspaces, or a few more, was about it, possibly before some left. A count does not say which workspaces it named, so one that had just
    # replaced another is taken as reported; if a member is latched, the link
    # still alerts.
    size = len(finding.workspace_ids)
    reported = any(
        seen(_count_claim(digest, count)) for count in range(size, size + COUNT_CLAIM_LOOKAHEAD + 1)
    )
    if reported:
        _claim_parts(store, finding)
        _record(store, finding.claim_key)
    _record(store, _migrated_claim(digest))
    return not reported


def _claim(store: Any, finding: Finding) -> bool:
    """Win the right to send the finding; False when another sweep already has.

    A claim that raises may still have been written, so treating it as lost
    could silence the alert for good: the finding goes out, and the worst that
    follows is a repeat.
    """
    return _record(store, finding.claim_key) is not False


def _claim_parts(store: Any, finding: Finding) -> None:
    """Claim what the finding named, so none of it is news again."""
    for key in (*finding.claims, *finding.covers):
        _record(store, key)


def _claim_by_count(store: Any, finding: Finding) -> None:
    """Keep a replica that still claims by count quiet about what is being sent.

    Only once the session is marked as looked up: an unmarked one would later
    read this count as an alert from before per-workspace claims.
    """
    digest = finding.tags.get("abuse_session")
    if digest and _record(store, _migrated_claim(digest)) is not None:
        _record(store, _count_claim(digest, len(finding.workspace_ids)))


def _record(store: Any, key: str) -> bool | None:
    """Claim one key: whether it was new, or None when the store failed."""
    try:
        return bool(store.record_webhook_event_once(ALERT_CLAIM_SOURCE, key))
    except Exception:  # noqa: BLE001 - see _claim
        log.warning("abuse_tripwire.claim_failed", exc_info=True)
        return None


def _emit(finding: Finding) -> bool:
    # claim_detail keeps findings that share a type fingerprint distinct inside
    # any alerts_once scope; the store claim above already dedupes each one.
    ops_alert(finding.message, fingerprint=finding.fingerprint, tags=finding.tags, claim_detail=finding.claim_key)
    # Claimed either way: a Sentry outage must not re-page every hour.
    return True


def run_hourly_tripwire_sweep(
    settings: Settings,
    store: Any,
    *,
    reader: TripwireReader | None = None,
    now: dt.datetime | None = None,
) -> list[Finding] | None:
    """The scheduled entry point. At most one sweep per UTC hour across replicas.

    Returns None when the sweep did not run (disabled, unconfigured, or another
    replica owns this hour).
    """
    if not settings.abuse_tripwires_enabled:
        return None
    if reader is None:
        if not (
            settings.operational_analytics_clickhouse_url
            and settings.operational_analytics_clickhouse_password
        ):
            return None
        from trusted_router.operational_analytics import OperationalAnalyticsClient

        reader = OperationalAnalyticsClient(
            base_url=settings.operational_analytics_clickhouse_url,
            user=settings.operational_analytics_clickhouse_user,
            password=settings.operational_analytics_clickhouse_password,
            database=settings.operational_analytics_clickhouse_database,
        )
    current = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    if not store.record_webhook_event_once(SWEEP_CLAIM_SOURCE, current.strftime("%Y-%m-%dT%H")):
        return None
    return run_tripwire_sweep(
        reader, store, now=current, auto_latch_linked=settings.abuse_tripwire_auto_latch_linked,
    )


def log_new_github_signup(
    *,
    workspace_id: str,
    github_created_at: str | None,
    now: dt.datetime | None = None,
) -> bool:
    """Log a signup whose GitHub account is under a day old. True when it was.

    Not an alert: the signup proceeds, it already receives no starter credit,
    and alone it leaves nobody anything to do. It is context. The hourly sweep
    reads the same fact from the owner's record and names it beside a real
    finding, and the PayPal guard refuses such an account's top-up.
    """
    current = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
    if not github_account_was_new(github_created_at, current):
        return False
    created = parse_time(github_created_at)
    age_minutes = int((current - created).total_seconds() // 60) if created else -1
    # Runs inside the signup: a failing log handler must not stop it.
    safe_log(
        log, logging.INFO, "abuse.signal new_github_account workspace=%s github_age_minutes=%s",
        workspace_id, age_minutes,
    )
    return True
