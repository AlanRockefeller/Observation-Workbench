"""Plain-language startup notice for unfinished Identify journal actions.

The journal deliberately pauses anything unfinished when the app starts. This
module turns those rows into a short list a person can act on: what each
action was, which observation, what happened, and whether sending it again is
harmless. It is pure (no Qt, no network) so the wording can be tested.

Identification and comment text is never shown here; only the kind of action
and the observation number, as in the other journal list views.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from observation_workbench.services.identify_action_presentation import (
    IdentifyActionPresentation,
    present_identify_action,
)

# Writes that set a state rather than add something: sending one again after
# it already went through changes nothing, so a retry can't duplicate.
# Withdrawing sets one specific identification to not current, so it counts.
DESIRED_STATE_TYPES = frozenset(
    {"reviewed", "favorite", "quality_metric", "withdraw_identification"}
)
UNCERTAIN_STATES = frozenset({"ambiguous", "submitted_unverified"})
# QMessageBox doesn't scroll, so a long list would push its buttons off screen.
MAX_LISTED = 10
_LISTED_STATES = frozenset(
    {"queued", "ambiguous", "submitted_unverified", "failed_retryable", "failed_terminal"}
)


@dataclass(frozen=True)
class PendingItem:
    """One thing the user may need to decide about, with any retry folded in."""

    action: IdentifyActionPresentation
    retry: IdentifyActionPresentation | None = None
    # Further queued retries of the same write. Sending them too would post it
    # more than once, so "Send now" leaves them paused.
    extra_retries: int = 0

    @property
    def queued(self) -> IdentifyActionPresentation | None:
        """The row that "Send now" would send, if any."""
        if self.retry is not None and self.retry.state == "queued":
            return self.retry
        return self.action if self.action.state == "queued" else None

    @property
    def harmless_to_resend(self) -> bool:
        return self.action.action_type in DESIRED_STATE_TYPES


@dataclass(frozen=True)
class RecoveryNotice:
    title: str
    text: str
    # Exactly the rows "Send now" may send; nothing else in the queue.
    send_ids: tuple[int, ...]
    needs_sign_in: bool

    @property
    def send_count(self) -> int:
        return len(self.send_ids)


def pending_items(rows: Iterable[Mapping]) -> list[PendingItem]:
    """Group unfinished rows, folding queued retries into their source row.

    An uncertain row is settled once any retry of it is confirmed (the desired
    result is on iNaturalist either way), so it is left out.
    """
    actions = [present_identify_action(row) for row in rows]
    by_id = {action.local_action_id: action for action in actions}
    children: dict[int, list[IdentifyActionPresentation]] = {}
    for action in actions:
        if action.parent_action_id is not None:
            children.setdefault(action.parent_action_id, []).append(action)

    def descendants(action_id: int) -> list[IdentifyActionPresentation]:
        found: list[IdentifyActionPresentation] = []
        stack = list(children.get(action_id, ()))
        seen: set[int] = set()
        while stack:
            child = stack.pop()
            if child.local_action_id in seen:
                continue
            seen.add(child.local_action_id)
            found.append(child)
            stack.extend(children.get(child.local_action_id, ()))
        return found

    items: list[PendingItem] = []
    folded: set[int] = set()
    for action in actions:
        if action.state not in _LISTED_STATES or action.local_action_id in folded:
            continue
        parent = by_id.get(action.parent_action_id or -1)
        if (
            action.state == "queued"
            and parent is not None
            and parent.state in UNCERTAIN_STATES
        ):
            continue  # shown with its source row
        retry = None
        extra_retries = 0
        if action.state in UNCERTAIN_STATES:
            later = descendants(action.local_action_id)
            if any(child.state == "confirmed" for child in later):
                continue
            queued = sorted(
                (c for c in later if c.state == "queued"),
                key=lambda c: c.local_action_id,
            )
            if queued:
                retry = queued[0]
                extra_retries = len(queued) - 1
                folded.update(c.local_action_id for c in queued)
        items.append(PendingItem(action, retry, extra_retries))
    items.sort(key=lambda item: (item.action.created_at or 0, item.action.local_action_id))
    return items


def rows_to_check(rows: Iterable[Mapping], login: str) -> list[int]:
    """Uncertain rows of this account that a read-only check could settle."""
    wanted = (login or "").strip().casefold()
    if not wanted:
        return []
    return [
        item.action.local_action_id
        for item in pending_items(rows)
        if item.action.state in UNCERTAIN_STATES
        and item.action.account_login.strip().casefold() == wanted
    ]


def build_recovery_notice(
    rows: Iterable[Mapping],
    *,
    login: str,
    signed_in: bool,
    checked_ids: Iterable[int] = (),
) -> RecoveryNotice | None:
    """The startup message, or None when nothing needs the user."""
    items = pending_items(rows)
    if not items:
        return None
    checked = set(checked_ids)
    me = (login or "").strip().casefold() if signed_in else ""
    lines: list[str] = []
    sendable: list[PendingItem] = []
    needs_sign_in = False
    for item in items:
        owner = item.action.account_login.strip()
        mine = bool(me) and owner.casefold() == me
        what = f"{item.action.intended_summary} on observation {item.action.observation_id}"
        when = item.action.created_text
        status = _status(item, checked)
        if owner and not mine:
            status += f" It belongs to {owner}; sign in as {owner} to deal with it."
            needs_sign_in = True
        elif item.queued is not None:
            sendable.append(item)
        lines.append(f"• {what} ({when}): {status}")
    send_ids = tuple(
        dict.fromkeys(item.queued.local_action_id for item in sendable)
    )
    if len(lines) > MAX_LISTED:
        hidden = len(lines) - MAX_LISTED
        lines = lines[:MAX_LISTED]
        lines.append(f"• …and {hidden} more. Show details… lists them all.")
        if sendable:
            lines.append(
                f"In all, {len(send_ids)} can be sent now, including any not "
                "listed here."
            )

    text = ["These Identify actions didn't finish last time. Nothing is sent "
            "until you say so.", "", *lines]
    advice: list[str] = []
    if sendable:
        if all(item.harmless_to_resend for item in sendable):
            advice.append(
                "Send now is safe: sending these again changes nothing if the "
                "first attempt already went through."
            )
        else:
            duplicates = [
                item for item in sendable
                if not item.harmless_to_resend and item.action.state in UNCERTAIN_STATES
            ]
            if duplicates:
                advice.append(
                    "Careful: if an identification or comment above did reach "
                    "iNaturalist, sending it again posts a duplicate. Check the "
                    "observation first (Show details… has a link)."
                )
            else:
                advice.append("Send now posts the waiting actions.")
    elif not me:
        advice.append("Sign in to iNaturalist to check or send them.")
        needs_sign_in = True
    else:
        advice.append(
            "Show details… lets you check each observation, retry, or stop "
            "tracking an action."
        )
    advice.append("Not now leaves everything paused; this message comes back next time.")
    return RecoveryNotice(
        title="Unfinished Identify actions",
        text="\n".join([*text, "", *advice]),
        send_ids=send_ids,
        needs_sign_in=needs_sign_in,
    )


def _status(item: PendingItem, checked: set[int]) -> str:
    action = item.action
    state = action.state
    error = f" ({action.error_summary})" if action.error_summary else ""
    if state == "queued":
        return "waiting to be sent."
    if state == "failed_retryable":
        return f"failed{error} and can be sent again."
    if state == "failed_terminal":
        return f"iNaturalist rejected it{error}; it can't be sent as it is."
    # Uncertain: the write may or may not have reached iNaturalist.
    if action.verification_status == "mismatched" and item.harmless_to_resend:
        status = "iNaturalist shows it didn't go through."
    elif action.verification_status == "not_found" and not item.harmless_to_resend:
        status = "it isn't on the observation as far as iNaturalist shows."
    elif state == "submitted_unverified":
        status = "sent, but iNaturalist hasn't confirmed it yet."
    else:
        status = (
            "the app stopped while sending it, so it may or may not have "
            "reached iNaturalist."
        )
        if action.local_action_id in checked:
            status += " Checking iNaturalist didn't settle it."
    if item.queued is not None:
        status += " A retry is ready to send."
        if item.extra_retries:
            count = item.extra_retries
            status += (
                f" {count} more {'retry stays' if count == 1 else 'retries stay'} "
                "paused so it isn't posted twice; cancel in Show details…."
            )
    return status
