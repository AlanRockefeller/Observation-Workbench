"""Write-time preconditions for guarded identifications.

A guarded identification carries a small, closed precondition dictionary in
its durable journal payload (see ``IDENTIFICATION_GUARD_KEYS`` in
``storage/cache_db.py``).  The Identify action manager re-reads the
observation immediately before the unsafe POST and calls
:func:`evaluate_identification_guard`; when it returns a skip, the write never
leaves the machine.

This module is deliberately Qt-free and network-free so that the same rules
drive the click-time preview in the Visual Bulk Identify grid and the
authoritative write-time check.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from observation_workbench.models import StudyObservation, StudyTaxon

# Skip reasons are journaled (as ``guard_skipped:<reason>``) and shown in the
# grid, so they are short, stable, metadata-only identifiers.
SKIP_ALREADY_IDENTIFIED_TARGET = "already_identified_target"
SKIP_ALREADY_IDENTIFIED = "already_identified"
SKIP_DNA_BARCODE = "dna_barcode"
SKIP_SOURCE_CHANGED = "source_changed"
SKIP_RELATIONSHIP_CHANGED = "taxon_relationship_changed"
SKIP_OBSERVATION_MISMATCH = "observation_mismatch"

GUARD_SKIP_PREFIX = "guard_skipped:"

SKIP_REASON_TEXT = {
    SKIP_ALREADY_IDENTIFIED_TARGET: "You already have a current identification of the target taxon",
    SKIP_ALREADY_IDENTIFIED: "You have already identified this observation",
    SKIP_DNA_BARCODE: (
        "Protected: the observation has a DNA Barcode ITS sequence that was "
        "not there when you clicked it; click it again to confirm"
    ),
    SKIP_SOURCE_CHANGED: "Its taxon no longer matches the URL's source taxon",
    SKIP_RELATIONSHIP_CHANGED: (
        "Its taxon changed, so the identification type (normal vs. explicit "
        "disagreement) would differ; click it again to re-queue"
    ),
    SKIP_OBSERVATION_MISMATCH: "The re-read observation did not match the queued one",
}


@dataclass(frozen=True)
class IdentificationGuard:
    """Typed view of one journaled guard dictionary."""

    source_taxon_id: int = 0
    source_provisional_name: str = ""
    require_source_match: bool = False
    skip_dna_barcode: bool = True
    skip_if_identified: bool = False
    # The user answered Yes to the DNA warning for this one write.  Recorded
    # so a journaled consent can be told apart from DNA protection being off;
    # the worker's checks do not read it.
    dna_consent: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "source_taxon_id": int(self.source_taxon_id),
            "source_provisional_name": str(self.source_provisional_name),
            "require_source_match": bool(self.require_source_match),
            "skip_dna_barcode": bool(self.skip_dna_barcode),
            "skip_if_identified": bool(self.skip_if_identified),
            "dna_consent": bool(self.dna_consent),
        }

    @classmethod
    def from_payload(cls, raw: Any) -> Optional["IdentificationGuard"]:
        if not isinstance(raw, Mapping):
            return None
        try:
            return cls(
                source_taxon_id=int(raw.get("source_taxon_id") or 0),
                source_provisional_name=str(raw.get("source_provisional_name") or ""),
                require_source_match=bool(raw.get("require_source_match")),
                skip_dna_barcode=bool(raw.get("skip_dna_barcode")),
                skip_if_identified=bool(raw.get("skip_if_identified")),
                dna_consent=bool(raw.get("dna_consent")),
            )
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class GuardDecision:
    proceed: bool
    reason: str = ""

    @property
    def text(self) -> str:
        return SKIP_REASON_TEXT.get(self.reason, self.reason)


def _ancestry_ids(taxon: Optional[StudyTaxon]) -> set[int]:
    if taxon is None:
        return set()
    return {
        int(part)
        for part in (taxon.ancestry or "").split("/")
        if part.strip().isdigit()
    }


def taxon_is_strict_ancestor_of(taxon: Optional[StudyTaxon], candidate_id: int) -> bool:
    """True when ``candidate_id`` is a proper ancestor of ``taxon``."""
    if taxon is None or not taxon.taxon_id:
        return False
    return int(candidate_id) != taxon.taxon_id and int(candidate_id) in _ancestry_ids(
        taxon
    )


def taxon_is_or_descends_from(taxon: Optional[StudyTaxon], ancestor_id: int) -> bool:
    if taxon is None or not taxon.taxon_id:
        return False
    return taxon.taxon_id == int(ancestor_id) or int(ancestor_id) in _ancestry_ids(
        taxon
    )


def identification_disagreement_for(
    observation: StudyObservation, target_taxon_id: int
) -> Optional[bool]:
    """Return the ``disagreement`` flag an identification of the target needs.

    When the target is a proper ancestor of the observation's current taxon a
    plain identification would merely *support* the finer name, so it is posted
    as an explicit disagreement (``True``).  Otherwise the target is on a
    different branch (or finer) and a normal identification (``None``)
    already conflicts with the current name.
    """
    taxon = observation.taxon or observation.community_taxon
    if taxon_is_strict_ancestor_of(taxon, target_taxon_id):
        return True
    return None


def observation_matches_source(
    observation: StudyObservation, guard: IdentificationGuard
) -> bool:
    provisional = (guard.source_provisional_name or "").strip().casefold()
    if provisional:
        return (
            observation.provisional_species_name or ""
        ).strip().casefold() == provisional
    if guard.source_taxon_id <= 0:
        return True
    return any(
        taxon_is_or_descends_from(taxon, guard.source_taxon_id)
        for taxon in (observation.taxon, observation.community_taxon)
    )


def user_current_identifications(observation: StudyObservation, login: str):
    key = (login or "").strip().casefold()
    if not key:
        return []
    return [
        ident
        for ident in observation.all_identifications
        if ident.current and (ident.user_login or "").casefold() == key
    ]


def evaluate_identification_guard(
    observation: StudyObservation,
    guard: IdentificationGuard,
    *,
    login: str,
    target_taxon_id: int,
    disagreement: Optional[bool],
) -> GuardDecision:
    """Decide whether a guarded identification may still be posted.

    Checks, in order: the account's existing current identifications, DNA
    barcode protection, the URL's source taxon (or provisional name), and that
    the target's relationship to the observation's taxon still calls for the
    queued disagreement flag.
    """
    mine = user_current_identifications(observation, login)
    if any(
        ident.taxon is not None and ident.taxon.taxon_id == int(target_taxon_id)
        for ident in mine
    ):
        return GuardDecision(False, SKIP_ALREADY_IDENTIFIED_TARGET)
    if guard.skip_if_identified and mine:
        return GuardDecision(False, SKIP_ALREADY_IDENTIFIED)
    if guard.skip_dna_barcode and (observation.dna_barcode_its or "").strip():
        return GuardDecision(False, SKIP_DNA_BARCODE)
    if guard.require_source_match and not observation_matches_source(
        observation, guard
    ):
        return GuardDecision(False, SKIP_SOURCE_CHANGED)
    expected = identification_disagreement_for(observation, target_taxon_id)
    if bool(expected) != bool(disagreement):
        return GuardDecision(False, SKIP_RELATIONSHIP_CHANGED)
    return GuardDecision(True)


def guard_skip_reason(last_error_json: Any) -> str:
    """Extract a guard skip reason from a journal row's ``last_error_json``."""
    import json

    try:
        data = json.loads(str(last_error_json or ""))
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    diagnostic = str(data.get("diagnostic") or "")
    if diagnostic.startswith(GUARD_SKIP_PREFIX):
        return diagnostic[len(GUARD_SKIP_PREFIX) :]
    return ""
