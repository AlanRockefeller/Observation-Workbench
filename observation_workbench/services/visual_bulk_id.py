"""Qt-free logic for the Visual Bulk Identify workflow.

The grid window (``ui/visual_bulk_id_window.py``) is a thin presentation
layer over this module:

* :class:`VisualBulkConfig` is the immutable result of the setup dialog.
* :func:`fetch_stable_page` pages an observations query by ascending
  observation ID with an ``id_above`` cursor (iNaturalist's recommended keyset
  pagination).  Unlike page numbers, the cursor cannot skip an observation
  when earlier observations leave the result set because an identification
  posted from this grid changed their taxon.
* :func:`item_status` derives each thumbnail's status from the durable
  Identify journal rows; the grid stores only action IDs, never a second copy
  of write state.

Every identification is posted through the application's
``IdentifyActionManager`` with a journaled
:class:`~observation_workbench.services.identification_guard.IdentificationGuard`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from observation_workbench.api.client import INatClient
from observation_workbench.api.parsers import parse_observation
from observation_workbench.models import StudyObservation
from observation_workbench.services.identification_guard import (
    SKIP_REASON_TEXT,
    IdentificationGuard,
    evaluate_identification_guard,
    guard_skip_reason,
    identification_disagreement_for,
    user_current_identifications,
)
from observation_workbench.services.identify_session import (
    ID_LIST_CHUNK,
    resolve_viewer_scoped_params,
    split_id_list,
)

PAGE_SIZE = 200
MIN_THUMBNAIL_SIZE = 100
MAX_THUMBNAIL_SIZE = 500
DEFAULT_THUMBNAIL_SIZE = 200

MODE_IMMEDIATE = "immediate"
MODE_SELECT = "select"

# Query parameters the stable loader owns.  Any value the pasted URL had for
# these is replaced, because ordering by ID is what makes the cursor safe.
# The URL's own ``id_above`` is not lost: it is folded into the cursor (see
# :func:`url_id_lower_bound`).  ``id_below`` is kept as an upper bound.
_STABLE_OWNED_PARAMS = frozenset({"order_by", "order", "id_above", "page", "per_page"})


def url_id_lower_bound(params: Iterable[tuple[str, str]]) -> int:
    """The pasted URL's ``id_above`` bound (0 when absent or invalid)."""
    bound = 0
    for key, value in params:
        if str(key).strip().casefold() != "id_above":
            continue
        try:
            bound = max(bound, int(str(value).strip()))
        except (TypeError, ValueError):
            continue
    return bound


# ---------------------------------------------------------------------------
# Configuration and session identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VisualBulkConfig:
    display_url: str
    source_key: str
    params: tuple[tuple[str, str], ...]
    target_taxon_id: int
    target_taxon_name: str
    target_taxon_rank: str = ""
    comment: str = ""
    source_taxon_id: int = 0
    source_taxon_name: str = ""
    source_provisional_name: str = ""
    require_source_match: bool = True
    skip_dna_barcode: bool = True
    exclude_identified: bool = False
    mode: str = MODE_IMMEDIATE

    def guard(self, *, dna_confirmed: bool = False) -> IdentificationGuard:
        """Journaled write-time guard for one click.

        ``dna_confirmed`` is set only after the user answered Yes to the DNA
        warning for that specific observation; DNA protection then no longer
        blocks that one write.  An observation that gains a DNA Barcode ITS
        field after an unconfirmed click is still skipped at write time.
        """
        has_source = bool(self.source_taxon_id or self.source_provisional_name)
        return IdentificationGuard(
            source_taxon_id=int(self.source_taxon_id or 0),
            source_provisional_name=self.source_provisional_name,
            require_source_match=bool(self.require_source_match and has_source),
            skip_dna_barcode=bool(self.skip_dna_barcode) and not dna_confirmed,
            skip_if_identified=bool(self.exclude_identified),
            dna_consent=bool(self.skip_dna_barcode) and dna_confirmed,
        )

    def as_json(self) -> str:
        data = asdict(self)
        data["params"] = [list(pair) for pair in self.params]
        return json.dumps(data, ensure_ascii=False, sort_keys=True)

    @classmethod
    def from_json(cls, text: str) -> Optional["VisualBulkConfig"]:
        try:
            data = json.loads(text)
            data["params"] = tuple(
                (str(key), str(value)) for key, value in data.get("params") or ()
            )
            return cls(**data)
        except (TypeError, ValueError, KeyError):
            return None


def session_key(account_login: str, source_key: str, target_taxon_id: int) -> str:
    """Stable identity of one review session: account + query + target taxon.

    Reopening the same URL for the same target as the same account resumes the
    earlier grid (positions, cursor and statuses) after an application restart.
    """
    canonical = json.dumps(
        [str(account_login).strip().casefold(), str(source_key), int(target_taxon_id)],
        separators=(",", ":"),
    )
    return "vb:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Stable pagination
# ---------------------------------------------------------------------------


@dataclass
class StablePage:
    observations: list[StudyObservation] = field(default_factory=list)
    # Cursor to resume from: the largest observation ID returned (for a
    # keyset query) or the next offset into an explicit ``id=`` list.
    next_cursor: int = 0
    exhausted: bool = False
    total_results: int = 0
    # Observations returned by the API but withheld from the grid (the
    # account already identified them and the session excludes those).
    excluded: int = 0


def stable_query_params(
    params: Iterable[tuple[str, str]],
) -> tuple[tuple[str, str], ...]:
    """Return ``params`` ordered by ascending observation ID."""
    kept = tuple(
        (str(key), str(value))
        for key, value in params
        if str(key).strip().casefold() not in _STABLE_OWNED_PARAMS
    )
    return (*kept, ("order_by", "id"), ("order", "asc"))


def _parse_results(
    client: INatClient, raw: Mapping[str, Any]
) -> tuple[list[StudyObservation], list[int]]:
    results = raw.get("results") or []
    if not isinstance(results, list):
        return [], []
    try:
        client.add_infrageneric_genus(results)
    except Exception:  # display-only enrichment must never block a page
        pass
    observations: list[StudyObservation] = []
    raw_ids: list[int] = []
    for record in results:
        if not isinstance(record, dict):
            continue
        try:
            raw_ids.append(int(record.get("id")))
        except (TypeError, ValueError):
            pass
        observation = parse_observation(record)
        if observation is not None and observation.obs_id > 0:
            observations.append(observation)
    return observations, raw_ids


def action_matches_config(
    action: Mapping[str, Any],
    config: VisualBulkConfig,
    *,
    dna_confirmed: bool = False,
) -> bool:
    """Whether a journaled identification still carries the grid's intent.

    A failed action is only re-queued unchanged when its target, comment and
    write-time guard equal what the current configuration would journal now;
    otherwise retrying it could post an old comment or skip a safeguard the
    user has since turned on.
    """
    raw = action.get("payload_json")
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return False
    if not isinstance(payload, Mapping):
        return False
    try:
        taxon_id = int(payload.get("taxon_id") or 0)
    except (TypeError, ValueError):
        return False
    stored = IdentificationGuard.from_payload(payload.get("guard"))
    if stored is None:
        return False
    # Consent journaled with this very action still counts: the tile's
    # in-memory consent is consumed once the action is journaled.
    consent = dna_confirmed or stored.dna_consent
    return (
        taxon_id == int(config.target_taxon_id)
        and str(payload.get("body") or "") == str(config.comment or "")
        and stored == config.guard(dna_confirmed=consent)
    )


def fetch_stable_page(
    client: INatClient,
    params: Sequence[tuple[str, str]],
    *,
    cursor: int,
    api_token: str = "",
    login: str = "",
    exclude_identified: bool = False,
    per_page: int = PAGE_SIZE,
) -> StablePage:
    """Fetch the page after ``cursor`` in a fixed, ID-ascending order.

    An explicit ``id=`` list keeps the pasted list order instead; its cursor
    is an offset into that list, fetched in API-sized chunks.
    """
    resolved = resolve_viewer_scoped_params(client, tuple(params), api_token)
    id_list, other_params = split_id_list(resolved)
    if id_list is not None:
        return _fetch_id_list_page(
            client,
            id_list,
            other_params,
            offset=cursor,
            api_token=api_token,
            login=login,
            exclude_identified=exclude_identified,
        )
    query = list(stable_query_params(resolved))
    # The URL's own lower bound still applies before the first page and
    # whenever it is above the paging cursor.
    lower = max(int(cursor), url_id_lower_bound(resolved))
    if lower > 0:
        query.append(("id_above", str(lower)))
    raw = client.get_observations(query, page=1, per_page=per_page, api_token=api_token)
    observations, raw_ids = _parse_results(client, raw)
    total = int(raw.get("total_results") or 0)
    next_cursor = max([cursor, *raw_ids]) if raw_ids else cursor
    kept, excluded = _apply_exclusion(observations, login, exclude_identified)
    return StablePage(
        observations=sorted(kept, key=lambda obs: obs.obs_id),
        next_cursor=next_cursor,
        exhausted=len(raw_ids) < per_page or next_cursor == cursor,
        total_results=total,
        excluded=excluded,
    )


def _fetch_id_list_page(
    client: INatClient,
    id_list: list[int],
    other_params: Sequence[tuple[str, str]],
    *,
    offset: int,
    api_token: str,
    login: str,
    exclude_identified: bool,
) -> StablePage:
    chunk = id_list[offset : offset + ID_LIST_CHUNK]
    if not chunk:
        return StablePage(
            next_cursor=offset, exhausted=True, total_results=len(id_list)
        )
    raw = client.get_observations(
        (*other_params, ("id", ",".join(str(i) for i in chunk))),
        page=1,
        per_page=ID_LIST_CHUNK,
        api_token=api_token,
    )
    observations, _raw_ids = _parse_results(client, raw)
    by_id = {obs.obs_id: obs for obs in observations}
    ordered = [by_id[obs_id] for obs_id in chunk if obs_id in by_id]
    kept, excluded = _apply_exclusion(ordered, login, exclude_identified)
    next_offset = offset + len(chunk)
    return StablePage(
        observations=kept,
        next_cursor=next_offset,
        exhausted=next_offset >= len(id_list),
        total_results=len(id_list),
        excluded=excluded,
    )


def _apply_exclusion(
    observations: list[StudyObservation], login: str, exclude_identified: bool
) -> tuple[list[StudyObservation], int]:
    if not exclude_identified or not login:
        return observations, 0
    kept = [obs for obs in observations if not user_current_identifications(obs, login)]
    return kept, len(observations) - len(kept)


def fetch_observations_by_ids(
    client: INatClient,
    obs_ids: Sequence[int],
    *,
    api_token: str = "",
) -> list[StudyObservation]:
    """Reload saved grid members by ID only, so earlier identifications that
    moved an observation out of the URL's results cannot drop it from the grid.
    """
    found: list[StudyObservation] = []
    for start in range(0, len(obs_ids), ID_LIST_CHUNK):
        chunk = [int(i) for i in obs_ids[start : start + ID_LIST_CHUNK]]
        raw = client.get_observations(
            (("id", ",".join(str(i) for i in chunk)),),
            page=1,
            per_page=ID_LIST_CHUNK,
            api_token=api_token,
        )
        observations, _raw_ids = _parse_results(client, raw)
        found.extend(observations)
    return found


# ---------------------------------------------------------------------------
# Thumbnail status, derived from the Identify journal
# ---------------------------------------------------------------------------

STATUS_NONE = ""
STATUS_SELECTED = "selected"
STATUS_PENDING = "pending"
STATUS_PAUSED = "paused"
STATUS_SUBMITTING = "submitting"
STATUS_POSTED = "posted"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_UNCERTAIN = "uncertain"
STATUS_WITHDRAWING = "withdrawing"
STATUS_WITHDRAWN = "withdrawn"

COMPLETED_STATUSES = frozenset({STATUS_POSTED, STATUS_SKIPPED, STATUS_WITHDRAWN})
PENDING_STATUSES = frozenset(
    {STATUS_PENDING, STATUS_PAUSED, STATUS_SUBMITTING, STATUS_WITHDRAWING}
)

LOCAL_SKIP_PREFIX = "skipped:"


@dataclass(frozen=True)
class ItemStatus:
    status: str = STATUS_NONE
    detail: str = ""


def item_status(
    identification: Optional[Mapping[str, Any]],
    withdrawal: Optional[Mapping[str, Any]] = None,
    *,
    local_state: str = "",
    authorized: bool = True,
) -> ItemStatus:
    """Derive one thumbnail's status from its journal rows.

    ``identification``/``withdrawal`` are Identify journal rows (or None);
    ``local_state`` records click-time skips that never reached the journal;
    ``authorized`` says whether a queued row currently holds dispatch
    permission (an unauthorized queued row is shown as paused).
    """
    if withdrawal is not None:
        state = str(withdrawal.get("state") or "")
        if state == "confirmed":
            return ItemStatus(STATUS_WITHDRAWN, "Your identification was withdrawn")
        if state == "queued":
            return ItemStatus(
                STATUS_WITHDRAWING if authorized else STATUS_PAUSED,
                "Withdrawal queued",
            )
        if state == "submitting":
            return ItemStatus(STATUS_WITHDRAWING, "Withdrawing…")
        if state in {"failed_retryable", "failed_terminal"}:
            return ItemStatus(STATUS_FAILED, "Withdrawal failed")
        if state in {"ambiguous", "submitted_unverified", "tracking_cancelled"}:
            return ItemStatus(
                STATUS_UNCERTAIN, "Withdrawal outcome unknown; verify before retrying"
            )
        # A cancelled withdrawal leaves the identification as it was.
    if identification is None:
        if local_state.startswith(LOCAL_SKIP_PREFIX):
            reason = local_state[len(LOCAL_SKIP_PREFIX) :]
            return ItemStatus(STATUS_SKIPPED, SKIP_REASON_TEXT.get(reason, reason))
        return ItemStatus(STATUS_NONE)
    state = str(identification.get("state") or "")
    if state == "queued":
        return ItemStatus(
            STATUS_PENDING if authorized else STATUS_PAUSED,
            "Queued" if authorized else "Queued; paused until you resume",
        )
    if state == "submitting":
        return ItemStatus(STATUS_SUBMITTING, "Posting…")
    if state == "confirmed":
        return ItemStatus(STATUS_POSTED, "Identification posted and verified")
    if state == "cancelled":
        reason = guard_skip_reason(identification.get("last_error_json"))
        if reason:
            return ItemStatus(STATUS_SKIPPED, SKIP_REASON_TEXT.get(reason, reason))
        return ItemStatus(STATUS_NONE)
    if state == "failed_retryable":
        return ItemStatus(STATUS_FAILED, _failure_text(identification, retryable=True))
    if state == "failed_terminal":
        return ItemStatus(STATUS_FAILED, _failure_text(identification, retryable=False))
    if state in {"ambiguous", "submitted_unverified", "tracking_cancelled"}:
        return ItemStatus(
            STATUS_UNCERTAIN,
            "The write may have reached iNaturalist; verify before trying again",
        )
    return ItemStatus(STATUS_NONE)


def _failure_text(action: Mapping[str, Any], *, retryable: bool) -> str:
    try:
        data = json.loads(str(action.get("last_error_json") or ""))
    except (TypeError, ValueError):
        data = {}
    diagnostic = str(data.get("diagnostic") or "") if isinstance(data, dict) else ""
    status = data.get("status") if isinstance(data, dict) else None
    if diagnostic == "authentication_expired_or_rejected" or status == 401:
        return "Sign-in expired or rejected; sign in again, then Retry"
    if diagnostic == "account_mismatch":
        return "Signed in as a different account"
    bits = ["Failed"]
    if status:
        bits.append(f"(HTTP {status})")
    bits.append("— Retry re-queues it" if retryable else "— click it to try again")
    return " ".join(bits)


# ---------------------------------------------------------------------------
# Click-time preview of the write-time guard
# ---------------------------------------------------------------------------


def observation_has_dna_barcode(observation: StudyObservation) -> bool:
    return bool((observation.dna_barcode_its or "").strip())


def local_click_check(
    observation: StudyObservation,
    config: VisualBulkConfig,
    login: str,
    *,
    dna_confirmed: bool = False,
) -> tuple[bool, str, Optional[bool]]:
    """Evaluate the guard against already-loaded data at click time.

    Returns ``(allowed, skip_reason, disagreement)``.  This only gives instant
    feedback; the manager re-reads the observation and re-evaluates the same
    guard immediately before posting.
    """
    disagreement = identification_disagreement_for(observation, config.target_taxon_id)
    decision = evaluate_identification_guard(
        observation,
        config.guard(dna_confirmed=dna_confirmed),
        login=login,
        target_taxon_id=config.target_taxon_id,
        disagreement=disagreement,
    )
    return decision.proceed, decision.reason, disagreement


def tooltip_html(observation: StudyObservation, status: ItemStatus) -> str:
    """Compact hover metadata for one thumbnail."""
    import html

    def esc(value: Any) -> str:
        return html.escape(str(value or ""))

    taxon = observation.taxon
    community = observation.community_taxon
    lines = [
        f"<b>#{observation.obs_id}</b> — {esc(taxon.display_name if taxon else 'Unknown')}"
    ]
    if community is not None and (
        taxon is None or community.taxon_id != taxon.taxon_id
    ):
        lines.append(f"Community: {esc(community.display_name)}")
    lines.append(
        f"By {esc(observation.observer_login)} · {esc(observation.observed_on or '?')}"
    )
    if observation.place_guess:
        lines.append(esc(observation.place_guess))
    grade = (observation.quality_grade or "").replace("_", " ")
    idents = [i for i in observation.all_identifications if i.current]
    lines.append(
        f"{esc(grade or 'unknown grade')} · {len(idents)} current ID(s) · "
        f"{len(observation.photos)} photo(s)"
    )
    recent = idents[-3:]
    for ident in recent:
        name = ident.taxon.display_name if ident.taxon else "?"
        lines.append(f"&nbsp;&nbsp;{esc(ident.user_login)}: {esc(name)}")
    if (observation.dna_barcode_its or "").strip():
        lines.append("<b>DNA Barcode ITS present</b>")
    if observation.provisional_species_name:
        lines.append(f"Provisional: {esc(observation.provisional_species_name)}")
    if status.status:
        lines.append(f"<i>{esc(status.status.capitalize())}: {esc(status.detail)}</i>")
    return "<br>".join(lines)
