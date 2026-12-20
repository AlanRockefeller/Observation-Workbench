"""Qt-free logic for MycoMap Vision Bulk Identify.

The card grid (``ui/vision_bulk_id_window.py``) loads a batch of
observations, asks MycoMap Vision about each one, and only once every card has
settled sorts the batch by Vision's confidence.  The order is then frozen: a
card never moves while it can be clicked.

Every click posts one identification, with no comment, through the shared
``IdentifyActionManager`` with a journaled
:class:`~observation_workbench.services.identification_guard.IdentificationGuard`.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from observation_workbench.api.client import INatClient
from observation_workbench.api.parsers import parse_taxon
from observation_workbench.models import StudyObservation, StudyTaxon
from observation_workbench.services.identification_guard import (
    IdentificationGuard,
    _ancestry_ids,
)
from observation_workbench.services.identify_session import (
    resolve_viewer_scoped_params,
    split_id_list,
)
from observation_workbench.services.vision_taxonomy import FUNGI_TAXON_ID
from observation_workbench.services.visual_bulk_id import (
    StablePage,
    _apply_exclusion,
    _fetch_id_list_page,
    _parse_results,
    fetch_observations_by_ids,
    fetch_stable_page,
)

ORDER_NEWEST = "newest"
ORDER_OLDEST = "oldest"

MAX_PREFETCH = 10
MIN_BATCH_SIZE = 8
MAX_BATCH_SIZE = 60
FIT_SCREEN_BATCH = 0  # batch size chosen from the window's size

MIN_CARD_SIZE = 180
MAX_CARD_SIZE = 560
DEFAULT_CARD_SIZE = 300

# Query parameters the newest-first loader owns (see fetch_batch).
_DESC_OWNED_PARAMS = frozenset({"order_by", "order", "id_below", "page", "per_page"})


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VisionBulkConfig:
    display_url: str
    source_key: str
    params: tuple[tuple[str, str], ...]
    source_label: str = ""
    history: bool = False
    order: str = ORDER_NEWEST
    batch_size: int = FIT_SCREEN_BATCH
    skip_dna_barcode: bool = True
    exclude_identified: bool = False
    prefetch_count: int = 1
    start_cursor: int = 0
    start_batch_number: int = 1

    def guard(self, *, dna_confirmed: bool = False) -> IdentificationGuard:
        """Journaled write-time guard for one click.

        Only URL searches offer the option to exclude existing IDs.
        """
        return IdentificationGuard(
            skip_dna_barcode=bool(self.skip_dna_barcode) and not dna_confirmed,
            skip_if_identified=self.exclude_identified,
            dna_consent=bool(self.skip_dna_barcode) and dna_confirmed,
        )


def progress_key(
    account_login: str, source_key: str, order: str, exclude_identified: bool = False
) -> str:
    """Identity of a resumable position: account + query + direction."""
    identity = [str(account_login).strip().casefold(), str(source_key), str(order)]
    # Preserve existing history cursors. Separate URL cursors by membership policy.
    if not source_key.startswith("identification-history:"):
        identity.append("unidentified" if exclude_identified else "all")
    canonical = json.dumps(
        identity,
        separators=(",", ":"),
    )
    return "vision:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def clamp_batch_size(value: Any) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return FIT_SCREEN_BATCH
    if size <= 0:
        return FIT_SCREEN_BATCH
    return max(MIN_BATCH_SIZE, min(MAX_BATCH_SIZE, size))


def clamp_card_size(value: Any) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        size = DEFAULT_CARD_SIZE
    return max(MIN_CARD_SIZE, min(MAX_CARD_SIZE, size))


# ---------------------------------------------------------------------------
# Loading batches
# ---------------------------------------------------------------------------


@dataclass
class HistoryPage(StablePage):
    duplicate_ids: int = 0
    unavailable: int = 0


def fetch_history_batch(
    client: INatClient,
    *,
    login: str,
    order: str,
    cursor: int,
    per_page: int,
    api_token: str,
) -> StablePage:
    """Select by when the user identified, then load the current observations."""
    newest = order == ORDER_NEWEST
    raw = client.get_identification_history(
        login, FUNGI_TAXON_ID, newest=newest, cursor=cursor, per_page=per_page
    )
    records = raw.get("results") or []
    ids = []
    observations = {}
    duplicates = 0
    for record in records:
        ident_id = int(record.get("id") or 0)
        if ident_id <= 0 or (
            cursor and (ident_id >= cursor if newest else ident_id <= cursor)
        ):
            raise ValueError("Unexpected identification history cursor")
        ids.append(ident_id)
        observation = record.get("observation") or {}
        oid = int(observation.get("id") or record.get("observation_id") or 0)
        if oid > 0:
            if oid in observations:
                duplicates += 1
            observations[oid] = None
    loaded = fetch_observations_by_ids(client, list(observations), api_token=api_token)
    by_id = {obs.obs_id: obs for obs in loaded}
    ordered = [by_id[oid] for oid in observations if oid in by_id]
    return HistoryPage(
        observations=ordered,
        duplicate_ids=duplicates,
        unavailable=len(records) - duplicates - len(ordered),
        next_cursor=(min(ids) if newest else max(ids)) if ids else cursor,
        exhausted=len(records) < per_page,
        total_results=int(raw.get("total_results") or 0),
    )


def _url_id_upper_bound(params: Iterable[tuple[str, str]]) -> int:
    bound = 0
    for key, value in params:
        if str(key).strip().casefold() != "id_below":
            continue
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        bound = number if bound <= 0 else min(bound, number)
    return bound


def fetch_batch(
    client: INatClient,
    params: Sequence[tuple[str, str]],
    *,
    cursor: int,
    order: str,
    per_page: int,
    api_token: str = "",
    login: str = "",
    exclude_identified: bool = False,
) -> StablePage:
    """Fetch the batch after ``cursor`` in a fixed observation-ID order.

    Oldest-first reuses Visual Bulk's ``id_above`` keyset paging.  Newest
    first is its mirror image: ``order_by=id&order=desc`` with an
    ``id_below`` cursor (0 = start from the newest).  A pasted ``id=`` list
    keeps its own order whichever direction is chosen.
    """
    per_page = max(1, min(200, int(per_page)))
    resolved = resolve_viewer_scoped_params(client, tuple(params), api_token)
    id_list, other_params = split_id_list(resolved)
    if id_list is not None:
        page = _fetch_id_list_page(
            client,
            id_list[: cursor + per_page],
            other_params,
            offset=cursor,
            api_token=api_token,
            login=login,
            exclude_identified=exclude_identified,
        )
        page.exhausted = page.next_cursor >= len(id_list)
        page.total_results = len(id_list)
        return page
    if order != ORDER_NEWEST:
        return fetch_stable_page(
            client,
            params,
            cursor=cursor,
            api_token=api_token,
            login=login,
            exclude_identified=exclude_identified,
            per_page=per_page,
        )
    query = [
        (str(key), str(value))
        for key, value in resolved
        if str(key).strip().casefold() not in _DESC_OWNED_PARAMS
    ]
    query += [("order_by", "id"), ("order", "desc")]
    upper = _url_id_upper_bound(resolved)
    if cursor > 0:
        upper = cursor if upper <= 0 else min(upper, int(cursor))
    if upper > 0:
        query.append(("id_below", str(upper)))
    raw = client.get_observations(query, page=1, per_page=per_page, api_token=api_token)
    observations, raw_ids = _parse_results(client, raw)
    total = int(raw.get("total_results") or 0)
    next_cursor = min(raw_ids) if raw_ids else cursor
    kept, excluded = _apply_exclusion(observations, login, exclude_identified)
    return StablePage(
        observations=sorted(kept, key=lambda obs: -obs.obs_id),
        next_cursor=next_cursor,
        exhausted=len(raw_ids) < per_page or (bool(cursor) and next_cursor == cursor),
        total_results=total,
        excluded=excluded,
    )


# ---------------------------------------------------------------------------
# Reading a Vision answer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VisionSuggestion:
    name: str
    rank: str = ""
    confidence: float | None = None

    def matches(
        self, taxon: StudyTaxon, matches_name: Callable[[int, str], bool]
    ) -> bool:
        if taxon.is_active is False:
            return matches_name(taxon.taxon_id, self.name)
        return self.name.casefold() == taxon.name.strip().casefold() or matches_name(
            taxon.taxon_id, self.name
        )

    @property
    def percent(self) -> str:
        return percent_text(self.confidence)


@dataclass(frozen=True)
class VisionVerdict:
    """What a card shows and what its clicks post.

    ``primary`` is Vision's own ``answer`` at the rank it chose; the
    alternatives are the next species (then genus) candidates.  A gate
    message (Vision could not confirm a fungus) makes nothing clickable.
    """

    primary: VisionSuggestion | None = None
    alternatives: tuple[VisionSuggestion, ...] = ()
    blocked: str = ""
    cached: bool = False
    top_species: VisionSuggestion | None = None

    def matches_current_id(
        self, taxon: StudyTaxon, matches_name: Callable[[int, str], bool]
    ) -> bool:
        """Hide agreement at the user's rank or any broader rank in its lineage."""
        if self.blocked:
            return False
        if taxon.is_active is False:
            # Old ancestry and spelling cannot resolve a split.
            return any(
                candidate and candidate.matches(taxon, matches_name)
                for candidate in (self.primary, self.top_species)
            )
        ancestors = _ancestry_ids(taxon)
        for candidate in (self.primary, self.top_species):
            if candidate is None:
                continue
            if candidate.matches(taxon, matches_name) or any(
                matches_name(ancestor, candidate.name) for ancestor in ancestors
            ):
                return True
            # A variety's binomial is available even if the local taxonomy
            # is still loading or the observation lacks an ancestry path.
            if taxon.rank.casefold() in {"subspecies", "variety", "form"}:
                words = taxon.name.casefold().split()
                if len(words) >= 3 and candidate.name.casefold().split() == words[:2]:
                    return True
        return False

    @property
    def confidence(self) -> float:
        if self.primary is None or self.primary.confidence is None:
            return 0.0
        return float(self.primary.confidence)


def verdict_from_result(
    result: Mapping[str, Any], *, max_alternatives: int = 3
) -> VisionVerdict:
    if not isinstance(result, Mapping):
        return VisionVerdict()
    blocked = gate_block_message(result)
    primary: VisionSuggestion | None = None
    answer = result.get("answer")
    if isinstance(answer, Mapping):
        primary = _suggestion(answer, default_rank="")
    seen: set[str] = {primary.name.casefold()} if primary else set()
    alternatives: list[VisionSuggestion] = []
    top_species = None
    ranks = result.get("ranks")
    if isinstance(ranks, Mapping):
        for rank in ("species", "genus"):
            values = ranks.get(rank)
            if not isinstance(values, list):
                continue
            if rank == "species" and values and isinstance(values[0], Mapping):
                top_species = _suggestion(values[0], default_rank=rank)
            for value in values:
                if len(alternatives) >= max_alternatives:
                    break
                if not isinstance(value, Mapping):
                    continue
                suggestion = _suggestion(value, default_rank=rank)
                if suggestion is None or suggestion.name.casefold() in seen:
                    continue
                seen.add(suggestion.name.casefold())
                alternatives.append(suggestion)
    return VisionVerdict(
        primary=primary,
        top_species=top_species,
        alternatives=tuple(alternatives),
        blocked=blocked,
        cached=result.get("cached") is True,
    )


def _suggestion(
    value: Mapping[str, Any], *, default_rank: str
) -> VisionSuggestion | None:
    name = strip_internal_suffix(str(value.get("name") or "").strip())
    if not name:
        return None
    rank = str(value.get("rank") or default_rank).strip().lower()
    if rank in {"variety", "subspecies", "form"}:
        rank = "species"  # the suffix was stripped to the species name
    confidence: float | None
    try:
        confidence = float(value.get("confidence"))
    except (TypeError, ValueError):
        confidence = None
    return VisionSuggestion(name=name, rank=rank, confidence=confidence)


def gate_block_message(result: Mapping[str, Any]) -> str:
    """Explain why a present fungus gate blocks applying a suggested name."""
    gate = result.get("gate")
    if not isinstance(gate, Mapping):
        return ""
    verdict = str(gate.get("verdict") or "").strip().casefold()
    if verdict == "fungus":
        return ""
    return str(gate.get("message") or "").strip() or (
        "Vision could not confirm that these photos show a fungus."
    )


def strip_internal_suffix(name: str) -> str:
    """Drop MycoMap-internal group labels (``-ca02``) and infraspecific ranks."""
    name = re.sub(r"-[a-z]{2}\d{2}$", "", name, flags=re.IGNORECASE)
    return re.sub(
        r"\s+(?:var|subvar|subsp|ssp|f|fo|forma)\.?\s+\S.*$",
        "",
        name,
        flags=re.IGNORECASE,
    )


def percent_text(value: object) -> str:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    return f"{number:.0%}"


def usage_text(result: Mapping[str, Any]) -> str:
    usage = result.get("usage") if isinstance(result, Mapping) else None
    if not isinstance(usage, Mapping):
        return ""
    try:
        used = int(usage.get("used"))
        limit = int(usage.get("limit"))
    except (TypeError, ValueError):
        return ""
    return f"Vision monthly use {used:,}/{limit:,}"


# Answers already received in this run of the application, so reopening a
# grid or stepping back to a batch does not spend the Vision allowance again.
_RESULT_CACHE: OrderedDict[int, dict] = OrderedDict()
_RESULT_CACHE_MAX = 3000


def cached_result(observation_id: int) -> dict | None:
    result = _RESULT_CACHE.get(int(observation_id))
    if result is not None:
        _RESULT_CACHE.move_to_end(int(observation_id))
    return result


def remember_result(observation_id: int, result: dict) -> None:
    _RESULT_CACHE[int(observation_id)] = result
    _RESULT_CACHE.move_to_end(int(observation_id))
    while len(_RESULT_CACHE) > _RESULT_CACHE_MAX:
        _RESULT_CACHE.popitem(last=False)


# ---------------------------------------------------------------------------
# Resolving a Vision name to exactly one iNaturalist taxon
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResolvedTaxon:
    taxon_id: int
    name: str
    rank: str = ""


def resolve_name_online(
    client: INatClient, name: str, local_ids: tuple[int, ...] = ()
) -> tuple[ResolvedTaxon, ...]:
    """Return exact fungal names. The UI confirms any difference in rank."""
    raw = client.get_taxa_autocomplete(name, per_page=10)
    found = _exact_fungal_taxa(raw, name)
    if not local_ids or len(raw.get("results") or []) >= 10:
        # A truncated autocomplete response cannot establish uniqueness.
        cursor = 0
        while len(found) < 2:
            candidates = client.get_active_fungal_names(name, id_above=cursor)
            records = candidates.get("results") or []
            found.update(_exact_fungal_taxa(candidates, name))
            if len(records) >= int(candidates.get("total_results") or 0):
                break
            ids = [int(record["id"]) for record in records]
            if not ids or min(ids) <= cursor or ids != sorted(ids):
                raise ValueError("Incomplete taxon search")
            cursor = ids[-1]
    # Autocomplete is a limited list. Verify missing local candidates against
    # live iNat data before using them, including any potential homonyms.
    missing = [tid for tid in local_ids if tid not in found]
    if missing:
        found.update(_exact_fungal_taxa(client.get_taxa_by_ids(missing), name))
    return tuple(found.values())


def _exact_fungal_taxa(raw: Mapping[str, Any], name: str) -> dict[int, ResolvedTaxon]:
    found: dict[int, ResolvedTaxon] = {}
    for record in raw.get("results") or []:
        if not isinstance(record, dict) or record.get("is_active") is False:
            continue
        taxon = parse_taxon(record)
        if taxon is None or taxon.taxon_id <= 0:
            continue
        if taxon.name.strip().casefold() != name.strip().casefold():
            continue
        if not record.get("name") or not taxon.rank:
            continue
        ancestry = {part for part in (taxon.ancestry or "").split("/") if part.strip()}
        if not (
            taxon.taxon_id == FUNGI_TAXON_ID
            or record.get("iconic_taxon_id") == FUNGI_TAXON_ID
            or taxon.iconic_taxon_name.casefold() == "fungi"
            or str(FUNGI_TAXON_ID) in ancestry
        ):
            continue
        found[taxon.taxon_id] = ResolvedTaxon(taxon.taxon_id, taxon.name, taxon.rank)
    return found


# ---------------------------------------------------------------------------
# Sorting
# ---------------------------------------------------------------------------

TIER_ACTIONABLE = 0
TIER_ALREADY = 1  # hidden when your current ID matches Vision
TIER_NO_SUGGESTION = 2


def card_sort_key(tier: int, confidence: float, position: int) -> tuple:
    """Clickable suggestions first, most confident at the top; ties keep the
    batch's loading order."""
    return (int(tier), -float(confidence or 0.0), int(position))


def observation_current_name(observation: StudyObservation) -> str:
    taxon = observation.taxon or observation.community_taxon
    return taxon.display_name if taxon is not None else "Unknown"


def short_location(place_guess: str) -> str:
    """Use the broad end of iNat's free-form place label without geocoding."""
    parts = [part.strip() for part in (place_guess or "").split(",") if part.strip()]
    if not parts:
        return ""
    country = parts[-1]
    if country.casefold() in {"us", "usa", "united states", "united states of america"}:
        country = "USA"
    region = parts[-2] if len(parts) > 1 else ""
    if country == "USA":
        region = re.sub(r"\s*\b[0-9]{5}(?:-[0-9]{4})?$", "", region).strip()
    # Free text can contain coordinates or street addresses instead of names.
    return ", ".join(
        part
        for part in (region, country)
        if part and not any(c.isdigit() for c in part)
    )
