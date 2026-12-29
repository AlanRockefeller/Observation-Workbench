"""Build action plans from a list of name changes (new combinations, synonymies).

When a paper renames a taxon, iNaturalist curators swap the old names, but
observations that were not already Research Grade stay stuck: old genus-level
IDs now conflict, provisional-name fields still hold the temporary code, or
only one person has identified them. This module finds those observations and
writes them into action plans (see :mod:`action_plan`) for a human to work
through in the Identify window. It never posts anything.

Input is one :class:`NameChange` per new name: the taxon to propose, the
observation-field values that mark an observation as belonging to it (the
temporary code, the basionym, spelling variants), and the identification
comment to use.

Each observation found is sorted into one of:

* ``sequence_backed``: a Provisional Species Name, Species Name Override or
  Barcode Inferred Species field names the taxon; plan an ID (or, where your
  ID is already there but others hold it back, a comment tagging them).
* ``unsequenced``: no sequence and no such field; plan a plain ID to be
  judged from the photos.
* ``demotes``: sequence-backed, but now Research Grade as another taxon, so
  the vote drops it to Needs ID until the other identifiers update.
* ``hold``: a sequence or a field that names something else, evidence that
  fits more than one of the changes equally, an observer who opted out of
  community ID (there or account-wide), or an ID listed in any change's hold
  list.
* skipped: already Research Grade at the taxon, casual, or nothing to add.

An observation found under several name changes is judged against each of them
before it is sorted, so the order of the changes doesn't matter: evidence for
one name wins over a hold or a photo-judged ID under another.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable, Mapping, Optional, Sequence

from observation_workbench.api.parsers import parse_observation
from observation_workbench.models import StudyObservation, StudyTaxon
from observation_workbench.services.action_plan import (
    ACTION_COMMENT,
    ActionPlan,
    ActionPlanError,
    PlannedAction,
    normalize_name,
    conflicting_identifier_logins,
    evaluate_planned_action,
    read_csv_rows,
    validate_plan_taxa,
)
from observation_workbench.services.bulk_disagree import observation_finished_at_target

NAME_FIELDS = (
    "Provisional Species Name",
    "Species Name Override",
    "Barcode Inferred Species or Name",
)
CHANGE_COLUMNS = (
    "taxon_id",
    "taxon_name",
    "field_values",
    "comment",
    "followup_comment",
    "tag_others",
    "photo_ids",
    "hold",
)
_YES = {"yes", "y", "true", "1"}
_NO = {"no", "n", "false", "0"}
DEFAULT_FOLLOWUP = "Could you take another look at your identification?"

KIND_SEQUENCE_BACKED = "sequence_backed"
KIND_DEMOTES = "demotes"
KIND_UNSEQUENCED = "unsequenced"
KIND_HOLD = "hold"
KIND_DONE = "done"
KIND_CASUAL = "casual"


@dataclass(frozen=True)
class NameChange:
    taxon_id: int
    taxon_name: str
    field_values: tuple[str, ...] = ()
    comment: str = ""
    followup_comment: str = ""
    tag_others: bool = True
    # False for taxa that can't be told apart without a sequence: unsequenced
    # observations then go to the hold list instead of a photo-judged plan.
    photo_ids: bool = True
    hold: Mapping[int, str] = field(default_factory=dict)


@dataclass
class HoldRow:
    observation_id: int
    taxon_name: str
    reason: str
    observation_taxon: str = ""
    quality_grade: str = ""
    fields: str = ""


@dataclass
class TaxonSummary:
    taxon_name: str
    found: int = 0
    done: int = 0
    casual: int = 0
    sequence_backed: int = 0
    demotes: int = 0
    comments: int = 0
    unsequenced: int = 0
    held: int = 0


@dataclass
class _Candidate:
    """How one observation sorts under one name change."""

    change_index: int
    change: NameChange
    kind: str
    action: Optional[PlannedAction]
    reason: str
    observation: StudyObservation
    # A name field matches this change, whatever the outcome above.
    named: bool = False


@dataclass
class NameChangePlans:
    sequence_backed: list[PlannedAction] = field(default_factory=list)
    # Sequence-backed IDs on observations now Research Grade as another
    # taxon: the vote demotes them to Needs ID until others update.
    demotes: list[PlannedAction] = field(default_factory=list)
    unsequenced: list[PlannedAction] = field(default_factory=list)
    hold: list[HoldRow] = field(default_factory=list)
    summaries: list[TaxonSummary] = field(default_factory=list)


def parse_name_changes(text: str) -> list[NameChange]:
    """Parse the name-changes CSV. ``|`` separates multiple values in a cell.

    ``hold`` entries are observation numbers, optionally ``number:reason``.
    """
    headers, rows, row_problems = read_csv_rows(text)
    missing = [c for c in ("taxon_id", "taxon_name") if c not in headers]
    problems: list[str] = []
    if missing:
        raise ActionPlanError(f"Missing column(s): {', '.join(missing)}.")
    unknown = [h for h in headers if h and h not in CHANGE_COLUMNS]
    if unknown:
        problems.append(f"Unknown column(s): {', '.join(unknown)}.")
    problems.extend(row_problems)
    changes: list[NameChange] = []
    for csv_row in rows:
        line, row = csv_row.line, csv_row.cells
        if not row.get("taxon_id", "").isdecimal() or not row.get("taxon_name"):
            problems.append(f"Line {line}: needs a numeric taxon_id and a taxon_name.")
            continue
        hold: dict[int, str] = {}
        for entry in _split(row.get("hold", "")):
            number, _, reason = entry.partition(":")
            if not number.strip().isdecimal():
                problems.append(f"Line {line}: hold entry {entry!r} is not a number.")
                continue
            hold[int(number)] = reason.strip() or "Listed in the hold column."
        flags = {}
        for column in ("tag_others", "photo_ids"):
            text = row.get(column, "").casefold() or "yes"
            if text not in _YES | _NO:
                problems.append(f"Line {line}: {column} must be yes or no.")
            flags[column] = text in _YES
        changes.append(
            NameChange(
                taxon_id=int(row["taxon_id"]),
                taxon_name=row["taxon_name"],
                field_values=tuple(_split(row.get("field_values", ""))),
                comment=row.get("comment", ""),
                followup_comment=row.get("followup_comment", ""),
                tag_others=flags["tag_others"],
                photo_ids=flags["photo_ids"],
                hold=hold,
            )
        )
    if not changes and not problems:
        problems.append("No name changes listed.")
    if problems:
        raise ActionPlanError("\n".join(problems))
    return changes


def build_name_change_plans(
    changes: Sequence[NameChange],
    *,
    login: str,
    fetch_observations: Callable[[Mapping[str, str]], Iterable[dict]],
    fetch_taxa: Callable[[Sequence[int]], Sequence[dict]],
    progress: Optional[Callable[[str], None]] = None,
) -> NameChangePlans:
    """Find and sort every observation touched by the name changes.

    ``fetch_observations(params)`` must return every raw ``/v1/observations``
    record for the query (all pages, ``verifiable=any`` already applied or
    added by the caller). ``fetch_taxa`` is as in :func:`validate_plan_taxa`.
    """
    # Validate the taxa exactly as the Identify window will when the plan is
    # opened, so a bad taxon_id fails here rather than after a long scan.
    probe = ActionPlan(
        "name changes",
        tuple(
            PlannedAction(
                index, taxon_id=c.taxon_id, taxon_name=c.taxon_name, line=index
            )
            for index, c in enumerate(changes, start=1)
        ),
    )
    taxa = validate_plan_taxa(probe, fetch_taxa).taxa
    plans = NameChangePlans()
    # An observation listed in one change's hold column stays out of every plan.
    holds = {i: reason for c in reversed(changes) for i, reason in c.hold.items()}
    candidates: dict[int, list[_Candidate]] = {}
    for index, change in enumerate(changes):
        summary = TaxonSummary(change.taxon_name)
        plans.summaries.append(summary)
        if progress:
            progress(change.taxon_name)
        records = _discover(change, fetch_observations)
        summary.found = len(records)
        wanted = {normalize_name(v) for v in (*change.field_values, change.taxon_name)}
        for raw in records.values():
            observation = parse_observation(raw)
            if observation is None:
                continue
            kind, action, reason = _classify(
                change, taxa[change.taxon_id], observation, raw, login, wanted, holds
            )
            if kind == KIND_DONE:
                summary.done += 1
            elif kind == KIND_CASUAL:
                summary.casual += 1
            candidates.setdefault(observation.obs_id, []).append(
                _Candidate(
                    index,
                    change,
                    kind,
                    action,
                    reason,
                    observation,
                    named=any(
                        normalize_name(v) in wanted for v in _name_labels(observation)
                    ),
                )
            )

    chosen = [_choose(found) for found in candidates.values()]
    for candidate in sorted(chosen, key=lambda c: c.change_index):
        _file_candidate(candidate, plans)
    return plans


def _choose(found: Sequence[_Candidate]) -> _Candidate:
    """The one outcome for an observation found under one or more name changes."""
    backed = [c for c in found if c.kind in (KIND_SEQUENCE_BACKED, KIND_DEMOTES)]
    if backed:
        # A change already finished here still competes when the fields name it
        # too: voting for the other one would undo a result they support.
        rivals = [
            c for c in found if c in backed or (c.kind == KIND_DONE and c.named)
        ]
        return _hold_if_contested(
            backed[0], rivals, "Fields match more than one name change"
        )
    for kind in (KIND_DONE, KIND_CASUAL):
        for candidate in found:
            if candidate.kind == kind:
                return candidate
    held = [c for c in found if c.kind == KIND_HOLD]
    if held:
        # Credit an explicit hold to the change that listed it.
        return next(
            (c for c in held if c.observation.obs_id in c.change.hold), held[0]
        )
    return _hold_if_contested(
        found[0], found, "Identified as more than one of the new names, no sequence"
    )


def _hold_if_contested(
    candidate: _Candidate, rivals: Sequence[_Candidate], reason: str
) -> _Candidate:
    """The candidate, or a hold when its rivals propose different taxa."""
    if len({c.change.taxon_id for c in rivals}) < 2:
        return candidate
    names = ", ".join(dict.fromkeys(c.change.taxon_name for c in rivals))
    return replace(candidate, kind=KIND_HOLD, action=None, reason=f"{reason}: {names}")


def _name_labels(observation: StudyObservation) -> list[str]:
    """The values of NAME_FIELDS, in that order; the first two are curated."""
    return [
        observation.provisional_species_name,
        observation.species_name_override,
        observation.barcode_inferred_name,
    ]


def _file_candidate(candidate: _Candidate, plans: NameChangePlans) -> None:
    summary = plans.summaries[candidate.change_index]
    observation, action = candidate.observation, candidate.action
    if candidate.kind == KIND_HOLD:
        summary.held += 1
        plans.hold.append(
            HoldRow(
                observation.obs_id,
                candidate.change.taxon_name,
                candidate.reason,
                observation.taxon.name if observation.taxon else "",
                observation.quality_grade,
                _field_summary(observation),
            )
        )
    elif candidate.kind == KIND_DEMOTES:
        summary.demotes += 1
        plans.demotes.append(action)
    elif candidate.kind == KIND_SEQUENCE_BACKED:
        plans.sequence_backed.append(action)
        if action.action == ACTION_COMMENT:
            summary.comments += 1
        else:
            summary.sequence_backed += 1
    elif candidate.kind == KIND_UNSEQUENCED:
        summary.unsequenced += 1
        plans.unsequenced.append(action)


def write_hold_report(path, rows: Iterable[HoldRow]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "observation_id",
                "taxon_name",
                "reason",
                "observation_taxon",
                "quality_grade",
                "fields",
                "url",
            ]
        )
        for row in rows:
            writer.writerow(
                [
                    row.observation_id,
                    row.taxon_name,
                    row.reason,
                    row.observation_taxon,
                    row.quality_grade,
                    row.fields,
                    f"https://www.inaturalist.org/observations/{row.observation_id}",
                ]
            )


def _discover(
    change: NameChange,
    fetch_observations: Callable[[Mapping[str, str]], Iterable[dict]],
) -> dict[int, dict]:
    # iNaturalist's field filter ignores quote style: a straight-quoted query
    # also returns values typed with curly quotes, so one spelling is enough.
    records: dict[int, dict] = {}
    queries: list[dict[str, str]] = [{"ident_taxon_id": str(change.taxon_id)}]
    for value in dict.fromkeys((*change.field_values, change.taxon_name)):
        for field_name in NAME_FIELDS:
            queries.append({f"field:{field_name}": value})
    for params in queries:
        for raw in fetch_observations(params):
            if isinstance(raw, dict) and raw.get("id"):
                records.setdefault(int(raw["id"]), raw)
    return records


def _classify(
    change: NameChange,
    target: StudyTaxon,
    observation: StudyObservation,
    raw: dict,
    login: str,
    wanted: set[str],
    holds: Mapping[int, str],
) -> tuple[str, Optional[PlannedAction], str]:
    if (observation.quality_grade or "").casefold() == "casual":
        return KIND_CASUAL, None, ""
    if observation_finished_at_target(observation, change.taxon_id):
        return KIND_DONE, None, ""
    if observation.obs_id in holds:
        return KIND_HOLD, None, holds[observation.obs_id]
    if _opted_out_of_community_taxon(raw):
        return KIND_HOLD, None, "The observer opted out of the community taxon."

    labels = _name_labels(observation)
    named_here = any(normalize_name(v) in wanted for v in labels if v)
    named_elsewhere = [v for v in labels if v and normalize_name(v) not in wanted]
    # Provisional Species Name and Species Name Override are set by people;
    # if one names the target and the other names something else, a person
    # has to decide. (Barcode Inferred names are automatic and often coarser.)
    curated_elsewhere = [v for v in labels[:2] if v and normalize_name(v) not in wanted]
    if named_here and curated_elsewhere:
        return (
            KIND_HOLD,
            None,
            f"Fields disagree: also named {', '.join(dict.fromkeys(curated_elsewhere))}",
        )
    sequenced = _has_sequence(raw)

    if not named_here and (named_elsewhere or sequenced):
        reason = (
            f"Fields name {', '.join(dict.fromkeys(named_elsewhere))}"
            if named_elsewhere
            else "Has a DNA sequence but no name field; check the sequence"
        )
        return KIND_HOLD, None, reason

    row = PlannedAction(
        observation.obs_id,
        taxon_id=change.taxon_id,
        taxon_name=target.name,
        comment=change.comment if named_here else "",
        tag_others=change.tag_others and named_here,
    )
    evaluation = evaluate_planned_action(row, observation, login, target)
    if not evaluation.ready:
        # Your ID is already there; if others hold it back, plan a comment.
        tags = conflicting_identifier_logins(
            observation, login, change.taxon_id, target
        )
        if not named_here or not tags:
            return KIND_DONE, None, ""
        followup = " ".join(
            part
            for part in (change.comment, change.followup_comment or DEFAULT_FOLLOWUP)
            if part
        )
        return (
            KIND_SEQUENCE_BACKED,
            PlannedAction(
                observation.obs_id,
                action=ACTION_COMMENT,
                taxon_id=change.taxon_id,
                taxon_name=target.name,
                comment=followup,
                tag_others=change.tag_others,
                note=_note(
                    observation,
                    "Your ID is already here; others hold it back",
                    sequenced,
                ),
            ),
            "",
        )
    if named_here:
        demotes = (observation.quality_grade or "").casefold() == "research"
        return (
            KIND_DEMOTES if demotes else KIND_SEQUENCE_BACKED,
            _with_note(
                row, _note(observation, "; ".join(evaluation.warnings), sequenced)
            ),
            "",
        )
    if not change.photo_ids:
        return (
            KIND_HOLD,
            None,
            "No sequence or name field, and this taxon can't be identified from photos",
        )
    if (observation.quality_grade or "").casefold() == "research":
        current = observation.taxon.name if observation.taxon else "another taxon"
        return (
            KIND_HOLD,
            None,
            f"Research Grade as {current} with no sequence; a vote would demote it",
        )
    return (
        KIND_UNSEQUENCED,
        _with_note(row, "No sequence or name field: judge from the photos."),
        "",
    )


def _opted_out_of_community_taxon(raw: dict) -> bool:
    """The observation's own setting, or else its observer's account-wide one."""
    here = (raw.get("preferences") or {}).get("prefers_community_taxon")
    if here is not None:
        return here is False
    account = (raw.get("user") or {}).get("preferences") or {}
    return account.get("prefers_community_taxa") is False


def _has_sequence(raw: dict) -> bool:
    """Any "DNA Barcode …" field (ITS, LSU, TEF1, …) with a value."""
    for item in raw.get("ofvs") or []:
        if not isinstance(item, dict):
            continue
        name = str(
            item.get("name") or (item.get("observation_field") or {}).get("name") or ""
        )
        if (
            name.casefold().startswith("dna barcode")
            and str(item.get("value") or "").strip()
        ):
            return True
    return False


def _note(observation: StudyObservation, extra: str, sequenced: bool = False) -> str:
    parts = [_field_summary(observation)]
    if sequenced:
        parts.append("DNA sequence present")
    if extra:
        parts.append(extra)
    return "; ".join(p for p in parts if p)


def _field_summary(observation: StudyObservation) -> str:
    pairs = (
        ("PSN", observation.provisional_species_name),
        ("Override", observation.species_name_override),
        ("Barcode name", observation.barcode_inferred_name),
    )
    return ", ".join(f"{label}={value}" for label, value in pairs if value)


def _with_note(action: PlannedAction, note: str) -> PlannedAction:
    return replace(action, note=note)


def _split(text: str) -> list[str]:
    return [part.strip() for part in (text or "").split("|") if part.strip()]
