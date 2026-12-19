"""Per-key budget ALERT emails.

When a key explicitly opts into alert mode (`budget_alert_only`), crossing a
daily/weekly/monthly window budget does NOT block the request — it emails the
workspace owner instead ("know when weird shit is happening" without stopping a
working app). Called from the gateway settle path AFTER the window usage is
booked, off the hot path via BackgroundTasks.

Dedup: at most one email per window per window-instance in the common case. The
key carries a JSON `budget_alerted` marker ({window: window_start_iso}); we mark
before sending so a sequential retry doesn't re-notify, and a window reset (new
floor) re-arms the alert. The marker read+write is NOT transactional, so two
settles crossing the same window in the same instant can both send a duplicate
alert. Accepted BY DESIGN (Joseph): an occasional extra "heads up" email is
harmless (no money effect — the enforcement gate is unaffected) and strict
at-most-once would need a conditional/transactional claim on the hot money-path
key row, not worth the complexity for an alert.

The marker says that someone went to send, not that it was sent. Once it was, that
is written in tr_settle_followup too, which settle_followup_drain reads: it tells
of the settles that a lease's auditor wrote (tell_of_window_totals).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

from trusted_router.config import Settings
from trusted_router.money import microdollars_to_decimal
from trusted_router.services.email import (
    EmailAddressRejected,
    EmailMessage,
    get_email_service,
    sendable_address,
)
from trusted_router.spend_windows import key_window_limits

log = logging.getLogger(__name__)


def maybe_send_budget_alerts(*, api_key_hash: str, workspace_id: str, settings: Settings) -> None:
    """Email the workspace owner for each window whose budget this key just
    crossed (alert mode only). No-op for limit-mode keys, keys without window
    budgets, or a store with no window-usage view."""
    from trusted_router.storage import STORE

    key = STORE.get_key_by_hash(api_key_hash)
    if key is None or not key.budget_alert_only:
        return
    # Alert on the CONFIGURED thresholds (key_window_limits), NOT enforced_window_limits
    # — enforced is {} in alert mode, but we still want to detect the crossing.
    limits = key_window_limits(key)  # {window: microdollars}; empty = nothing to alert on
    if not limits:
        return
    usage = STORE.typed_key_usage(api_key_hash)
    if usage is None:
        return  # no window-usage view (typed off) — nothing to compare against
    windows: dict[str, int] = usage.get("windows") or {}

    floors: dict[str, datetime] = usage["window_starts"]
    alerted = dict(key.budget_alerted or {})
    crossings: list[tuple[str, int, int]] = []
    for window, limit in limits.items():
        used = int(windows.get(window, 0))
        if used < limit:
            continue
        floor_iso = floors[window].isoformat()
        if alerted.get(window) == floor_iso:
            continue  # already alerted for THIS window instance
        crossings.append((window, used, limit))
        alerted[window] = floor_iso
    if not crossings:
        return
    # Mark before sending so a sequential retry doesn't re-notify. Not
    # transactional -> a rare concurrent duplicate is accepted (see module docstring).
    STORE.update_key(api_key_hash, {"budget_alerted": alerted})
    sent = _deliver(api_key_hash, key.name, workspace_id, crossings, settings)
    if sent and settings.fastpath_settle_followups:
        # Not told again by the drain, if the key has marked settles too.
        from trusted_router.storage_gcp_settle_followups import settle_followups

        try:
            settle_followups().told(workspace_id, api_key_hash, [(window, floors[window], used) for window, used, _ in crossings])
        except Exception:
            log.exception("budget_alert.told_write_failed key=%s ws=%s", api_key_hash, workspace_id)


def tell_of_window_totals(
    *, api_key_hash: str, workspace_id: str, totals: list[tuple[str, datetime, int]], settings: Settings,
    before_dispatch: Callable[[], bool],
) -> tuple[list[bool], Exception | None]:
    """As maybe_send_budget_alerts, of totals already read: the key's usage in
    each window instance, by its window and start, with no window twice. An
    instance may have ended since, so the email says when each began
    (settle_followup_drain).

    Returns in which instances the key is over a budget, and what kept its owner from
    being told of them, if something did, as before_dispatch does if it says, asked
    just before, not to send: the caller tries again. It also knows what was told
    before: the key's marker does not say that."""
    from trusted_router.storage import STORE

    key = STORE.get_key_by_hash(api_key_hash)
    if key is None or not key.budget_alert_only:
        return [False] * len(totals), None
    limits = key_window_limits(key)
    crossings: list[tuple[str, int, int]] = []
    told_of: dict[str, str] = {}
    over = []
    for window, start, used in totals:
        crossed = window in limits and used >= limits[window]
        if crossed:
            began = start.astimezone(UTC)
            crossings.append((f"{window} (from {began:%Y-%m-%d} UTC)", used, limits[window]))
            told_of[window] = began.isoformat()
        over.append(crossed)
    if crossings:
        try:
            message = _message(api_key_hash, key.name, workspace_id, crossings)
            if message is not None:
                _send(message, settings, before_dispatch)
        except Exception as exc:  # noqa: BLE001 - the caller's to tell of
            return over, exc
        try:
            # As it is by now, and each window's on to this start and never back to
            # an older one, or that path tells again of the window that is open.
            # Both are UTC midnights in one form.
            marker = (STORE.get_key_by_hash(api_key_hash) or key).budget_alerted or {}
            STORE.update_key(api_key_hash, {"budget_alerted": {
                **marker, **{window: max(start, marker.get(window, "")) for window, start in told_of.items()}}})
        except Exception:  # the email is sent: at worst that path sends its own
            log.exception("budget_alert.mark_failed key=%s ws=%s", api_key_hash, workspace_id)
    return over, None


def _send(message: EmailMessage, settings: Settings, before_dispatch: Callable[[], bool]) -> None:
    """Send it, or raise. An address that can get no mail gets none, which is no
    reason to try again; one that has come to be such a one since this looked is
    found to be at the next try."""
    service = get_email_service(settings)
    if not service.can_receive_product_email(message.to):
        return
    try:
        sent = service.send(message, before_dispatch=before_dispatch)
    except EmailAddressRejected:
        # SES says the same of a sender of ours that it cannot read.
        if sendable_address(message.to) is None:
            return
        raise
    if not sent:
        raise RuntimeError("a budget alert was not sent")


def _deliver(
    api_key_hash: str,
    key_name: str,
    workspace_id: str,
    crossings: list[tuple[str, int, int]],
    settings: Settings,
) -> bool:
    """Returns whether it was sent."""
    message = _message(api_key_hash, key_name, workspace_id, crossings)
    if message is None:
        return False
    try:
        return get_email_service(settings).send(message)
    except (
        Exception
    ):  # best-effort: the window is already marked (at-most-once); make a drop observable
        log.exception("budget_alert.delivery_failed key=%s ws=%s", api_key_hash, workspace_id)
        return False


def _message(
    api_key_hash: str, key_name: str, workspace_id: str, crossings: list[tuple[str, int, int]]
) -> EmailMessage | None:
    """The email to the workspace's owner, if it has one with an address."""
    from trusted_router.storage import STORE

    workspace = STORE.get_workspace(workspace_id)
    if workspace is None:
        return None
    owner = STORE.get_user(workspace.owner_user_id)
    if owner is None or not owner.email:
        log.info("budget_alert.no_owner_email key=%s ws=%s", api_key_hash, workspace_id)
        return None
    attribution = STORE.get_acquisition_attribution(workspace_id)
    touch = attribution.last_touch if attribution is not None else {}
    return build_budget_alert_email(
        to=owner.email,
        key_name=key_name,
        workspace_name=workspace.name,
        crossings=crossings,
        acquisition_source=touch.get("utm_source"),
        acquisition_medium=touch.get("utm_medium"),
        acquisition_campaign=touch.get("utm_campaign"),
    )


def _usd(micro: int) -> str:
    return f"${microdollars_to_decimal(micro)}"


def build_budget_alert_email(
    *,
    to: str,
    key_name: str,
    workspace_name: str,
    crossings: list[tuple[str, int, int]],
    from_name: str = "TrustedRouter",
    acquisition_source: str | None = None,
    acquisition_medium: str | None = None,
    acquisition_campaign: str | None = None,
) -> EmailMessage:
    windows = ", ".join(w for w, _, _ in crossings)
    subject = f"[{from_name}] Budget alert: key “{key_name}” crossed its {windows} budget"
    lines = [
        f"Heads up — the API key “{key_name}” in workspace “{workspace_name}” has "
        "crossed a spend budget you set as an alert.",
        "",
        "The key is STILL WORKING (alert mode does not block requests). This is "
        "just so you know spend is higher than expected:",
        "",
    ]
    for window, used, limit in crossings:
        lines.append(f"  • {window}: {_usd(used)} used of a {_usd(limit)} budget")
    lines += [
        "",
        "To hard-stop this key when a budget is crossed, switch it to Limit mode "
        "in the console (Console → API Keys → uncheck “Alert only”).",
    ]
    text = "\n".join(lines)
    html_rows = "".join(
        f"<li>{win}: <strong>{_usd(used)}</strong> used of a {_usd(lim)} budget</li>"
        for win, used, lim in crossings
    )
    html = (
        f"<p>Heads up — the API key “<strong>{key_name}</strong>” in workspace "
        f"“{workspace_name}” has crossed a spend budget you set as an alert.</p>"
        "<p>The key is <strong>still working</strong> (alert mode does not block "
        "requests). This is just so you know spend is higher than expected:</p>"
        f"<ul>{html_rows}</ul>"
        "<p>To hard-stop this key when a budget is crossed, switch it to Limit mode "
        "in the console (Console → API Keys → uncheck “Alert only”).</p>"
    )
    return EmailMessage(
        to=to,
        subject=subject,
        text_body=text,
        html_body=html,
        mail_class="budget_alert",
        sender_profile="alerts",
        acquisition_source=acquisition_source,
        acquisition_medium=acquisition_medium,
        acquisition_campaign=acquisition_campaign,
    )
