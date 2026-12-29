"""Action plans: a reviewed list of identifications and comments to post.

An action plan is a CSV file with one row per observation, saying what the
user intends to post there: an identification of one taxon, or a comment
only. A plan never posts anything by itself. The Identify window walks the
plan's observations with their photos, shows what each row would post after
re-checking it against freshly loaded observation details, and opens the
normal Add ID or Comment dialog pre-filled; the user reviews the photos and
presses Submit. One human confirmation per write is the point of the design.

CSV columns (header row required; column order is free):

``observation_id``
    Required. A number, or an iNaturalist observation URL.
``action``
    ``identify`` (default) or ``comment``.
``taxon_id`` / ``taxon_name``
    Required for ``identify``; both, so a typo in either is caught when the
    plan is loaded. Optional for ``comment``, where the taxon decides which
    identifiers to tag and when the comment is no longer needed.
``comment``
    Identification body, or the comment text for ``comment`` rows.
``tag_others``
    ``yes`` to @-mention identifiers whose current ID differs from the
    taxon. Default ``no``.
``note``
    Shown to the reviewer; never posted.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional, Sequence

from observation_workbench.api.parsers import parse_taxon
from observation_workbench.models import StudyObservation, StudyTaxon
from observation_workbench.services.bulk_disagree import (
    collect_other_identifier_logins,
    current_user_has_taxon,
    observation_finished_at_target,
    taxon_is_strict_ancestor,
)

ACTION_IDENTIFY = "identify"
ACTION_COMMENT = "comment"
ACTIONS = (ACTION_IDENTIFY, ACTION_COMMENT)

COLUMNS = (
    "observation_id",
    "action",
    "taxon_id",
    "taxon_name",
    "comment",
    "tag_others",
    "note",
)

STATE_READY = "ready"
STATE_DONE = "done"

_TRUE = {"yes", "y", "true", "1"}
_FALSE = {"no", "n", "false", "0", ""}
_OBSERVATION_URL = re.compile(r"/observations/(\d+)(?:[/?#]|$)")


class ActionPlanError(ValueError):
    """A plan file that cannot be used; the message lists every problem."""


class EmptyActionPlanError(ActionPlanError):
    """A well-formed plan with no rows, such as a generated file for no matches."""


@dataclass(frozen=True)
class CsvRow:
    line: int
    cells: Mapping[str, str]


def read_csv_rows(text: str) -> tuple[list[str], list[CsvRow], list[str]]:
    """Read a header-row CSV as (casefolded headers, non-blank rows, problems).

    Stricter than csv.DictReader, which silently drops cells beyond the header
    (an unquoted comma in a comment), keeps only the last of two columns with
    the same name, and accepts a quote that is never closed (every later row
    then becomes part of one cell). Any of these would post something its
    author didn't write.
    """
    reader = csv.reader(io.StringIO(text.lstrip("\ufeff"), newline=""), strict=True)
    headers: list[str] = []
    rows: list[CsvRow] = []
    problems: list[str] = []
    line = 1
    try:
        headers = [cell.strip().casefold() for cell in next(reader, [])]
        named = [header for header in headers if header]
        for header in dict.fromkeys(named):
            if named.count(header) > 1:
                problems.append(
                    f"Line {line}: the {header} column appears more than once."
                )
        line = reader.line_num + 1
        for raw in reader:
            cells = [cell.strip() for cell in raw]
            if any(cell and not header for header, cell in zip(headers, cells)):
                problems.append(
                    f"Line {line}: a cell with text is in a column that has no name."
                )
            elif any(cells[len(headers) :]):
                problems.append(
                    f"Line {line}: more cells than the header has columns; put "
                    "double quotes around text that contains commas."
                )
            elif any(cells):
                padded = cells + [""] * (len(headers) - len(cells))
                rows.append(CsvRow(line, dict(zip(headers, padded))))
            line = reader.line_num + 1
    except csv.Error as exc:
        raise ActionPlanError(
            f"Line {line}: this row can't be read ({exc}). Check that every "
            "double quote around a cell is closed, and that quotes inside a "
            "quoted cell are doubled."
        ) from exc
    return headers, rows, problems


@dataclass(frozen=True)
class PlannedAction:
    observation_id: int
    action: str = ACTION_IDENTIFY
    taxon_id: int = 0
    taxon_name: str = ""
    comment: str = ""
    tag_others: bool = False
    note: str = ""
    line: int = 0

    @property
    def is_identification(self) -> bool:
        return self.action == ACTION_IDENTIFY


@dataclass(frozen=True)
class ActionPlan:
    name: str
    actions: tuple[PlannedAction, ...]
    # Filled by validate_plan_taxa: the live iNaturalist record of every taxon
    # the plan names, so the Add ID dialog can select it by ID, never by a
    # name search that could pick a homonym.
    taxa: Mapping[int, StudyTaxon] = field(default_factory=dict)

    @property
    def observation_ids(self) -> tuple[int, ...]:
        return tuple(action.observation_id for action in self.actions)

    @cached_property
    def _positions(self) -> dict[int, int]:
        """Observation ID to 1-based row; parsing allows one row for each."""
        return {a.observation_id: i for i, a in enumerate(self.actions, start=1)}

    def action_for(self, observation_id: int) -> Optional[PlannedAction]:
        position = self.position_of(observation_id)
        return self.actions[position - 1] if position else None

    def position_of(self, observation_id: int) -> int:
        """1-based row position of an observation in the plan, or 0."""
        return self._positions.get(int(observation_id), 0)


@dataclass(frozen=True)
class PlanEvaluation:
    """What one plan row would do to the observation as it is now."""

    state: str
    reason: str = ""
    body: str = ""
    disagreement: bool = False
    tag_logins: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.state == STATE_READY


def parse_action_plan(text: str, *, name: str = "") -> ActionPlan:
    """Parse plan CSV text, collecting every problem before raising."""
    headers, rows, row_problems = read_csv_rows(text)
    if "observation_id" not in headers:
        raise ActionPlanError(
            "The plan needs a header row with at least an observation_id column. "
            f"Known columns: {', '.join(COLUMNS)}."
        )
    unknown = [h for h in headers if h and h not in COLUMNS]
    if "reason" in headers and "action" not in headers:
        raise ActionPlanError(
            "This is a hold report (hold.csv): observations to leave alone, "
            "with reasons. It isn't a plan; open one of the plan_*.csv files."
        )
    problems: list[str] = []
    if unknown:
        problems.append(f"Unknown column(s): {', '.join(unknown)}.")
    problems.extend(row_problems)

    actions: list[PlannedAction] = []
    seen: dict[int, int] = {}
    for csv_row in rows:
        line = csv_row.line
        try:
            action = _parse_row(csv_row.cells, line)
        except ActionPlanError as exc:
            problems.append(str(exc))
            continue
        if action.observation_id in seen:
            problems.append(
                f"Line {line}: observation {action.observation_id} is already "
                f"planned on line {seen[action.observation_id]}; use one row per "
                "observation."
            )
            continue
        seen[action.observation_id] = line
        actions.append(action)

    if not actions and not problems:
        raise EmptyActionPlanError("The plan has no rows.")
    if problems:
        raise ActionPlanError("\n".join(problems))
    return ActionPlan(name=name, actions=tuple(actions))


def load_action_plan(path: str | Path) -> ActionPlan:
    plan_path = Path(path)
    return parse_action_plan(plan_path.read_text(encoding="utf-8"), name=plan_path.stem)


def write_action_plan(path: str | Path, actions: Iterable[PlannedAction]) -> None:
    """Write a plan CSV that parse_action_plan reads back unchanged."""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(COLUMNS))
        writer.writeheader()
        for action in actions:
            writer.writerow(
                {
                    "observation_id": action.observation_id,
                    "action": action.action,
                    "taxon_id": action.taxon_id or "",
                    "taxon_name": action.taxon_name,
                    "comment": action.comment,
                    "tag_others": "yes" if action.tag_others else "no",
                    "note": action.note,
                }
            )


def validate_plan_taxa(
    plan: ActionPlan,
    fetch_taxa: Callable[[Sequence[int]], Sequence[dict]],
) -> ActionPlan:
    """Check every planned taxon against iNaturalist; return the plan with taxa.

    ``fetch_taxa`` takes taxon IDs and returns raw ``/taxa`` records (for
    example ``lambda ids: client.get_taxa_by_ids(ids)["results"]``). A taxon
    that is missing, inactive, or whose name differs from the plan's
    ``taxon_name`` is an error, because the row would post something other
    than what its author wrote.
    """
    wanted = sorted({a.taxon_id for a in plan.actions if a.taxon_id > 0})
    records = {
        int(record.get("id") or 0): record
        for record in (fetch_taxa(wanted) if wanted else [])
        if isinstance(record, dict)
    }
    problems: list[str] = []
    taxa: dict[int, StudyTaxon] = {}
    for taxon_id in wanted:
        record = records.get(taxon_id)
        taxon = parse_taxon(record) if record else None
        if taxon is None:
            problems.append(f"Taxon {taxon_id} was not found on iNaturalist.")
            continue
        if record.get("is_active") is False:
            problems.append(
                f"Taxon {taxon_id} ({taxon.name}) is inactive on iNaturalist; "
                "plan the current name instead."
            )
            continue
        taxa[taxon_id] = taxon
    for action in plan.actions:
        taxon = taxa.get(action.taxon_id)
        if taxon is None or not action.taxon_name:
            continue
        if normalize_name(taxon.name) != normalize_name(action.taxon_name):
            problems.append(
                f"Line {action.line}: taxon {action.taxon_id} is {taxon.name} on "
                f"iNaturalist, not {action.taxon_name}."
            )
    if problems:
        raise ActionPlanError("\n".join(dict.fromkeys(problems)))
    return replace(plan, taxa=taxa)


def evaluate_planned_action(
    action: PlannedAction,
    observation: StudyObservation,
    login: str,
    target_taxon: Optional[StudyTaxon] = None,
) -> PlanEvaluation:
    """Decide, from current observation data, whether a row still needs posting.

    Call this with freshly loaded details: the journal posts without
    re-reading the observation, so this is the only stale-data check.
    """
    target_name = target_taxon.name if target_taxon else action.taxon_name
    tags: tuple[str, ...] = ()
    if action.tag_others and action.taxon_id:
        tags = conflicting_identifier_logins(
            observation, login, action.taxon_id, target_taxon
        )

    if action.action == ACTION_COMMENT:
        if _already_commented(observation, login, action.comment):
            return PlanEvaluation(STATE_DONE, "You already posted this comment.")
        if action.taxon_id and observation_finished_at_target(
            observation, action.taxon_id
        ):
            return PlanEvaluation(
                STATE_DONE, f"Already Research Grade as {target_name}."
            )
        if action.tag_others and action.taxon_id and not tags:
            return PlanEvaluation(
                STATE_DONE,
                f"Nobody left to tag: no identifier who can be tagged still "
                f"disagrees with {target_name}.",
            )
        return PlanEvaluation(
            STATE_READY,
            body=compose_plan_body(action.comment, tags),
            tag_logins=tags,
        )

    if observation_finished_at_target(observation, action.taxon_id):
        return PlanEvaluation(STATE_DONE, f"Already Research Grade as {target_name}.")
    if current_user_has_taxon(observation, login, action.taxon_id):
        return PlanEvaluation(
            STATE_DONE, f"Your current identification is already {target_name}."
        )

    current = observation.community_taxon or observation.taxon
    # Same rule as the website: the explicit-disagreement flag only means
    # something when the new ID is an ancestor of the current taxon.
    disagreement = bool(
        current is not None and taxon_is_strict_ancestor(current, action.taxon_id)
    )
    return PlanEvaluation(
        STATE_READY,
        body=compose_plan_body(action.comment, tags),
        disagreement=disagreement,
        tag_logins=tags,
        warnings=_identification_warnings(action, observation, login, target_name),
    )


def conflicting_identifier_logins(
    observation: StudyObservation,
    login: str,
    target_taxon_id: int,
    target_taxon: Optional[StudyTaxon] = None,
) -> tuple[str, ...]:
    """Identifiers whose current ID works against the target taxon.

    That is an ID outside the target's lineage, or an ancestor ID posted as an
    explicit disagreement. Ancestor IDs that merely support the target (a
    genus-level ID under a species proposal) and descendant IDs are not tagged.
    Without the target's ancestry this falls back to tagging every differing
    identifier. The users-not-to-tag list and the posting user are excluded.
    """
    if target_taxon is None or not target_taxon.ancestry:
        return tuple(
            collect_other_identifier_logins(observation, login, target_taxon_id)
        )
    target = int(target_taxon_id)
    target_ancestors = _ancestry_ids(target_taxon.ancestry)
    allowed = set(collect_other_identifier_logins(observation, login, target))
    logins: list[str] = []
    for ident in observation.all_identifications:
        taxon = ident.taxon
        user = (ident.user_login or "").strip()
        if not ident.current or taxon is None or not taxon.taxon_id or not user:
            continue
        if user not in allowed or user in logins:
            continue
        if taxon.taxon_id in target_ancestors:
            if ident.disagreement:
                logins.append(user)
            continue
        if target in _ancestry_ids(taxon.ancestry):
            continue  # a finer ID inside the target
        logins.append(user)
    return tuple(logins)


def compose_plan_body(comment: str, tag_logins: Sequence[str]) -> str:
    text = (comment or "").strip()
    mentions = " ".join(f"@{login}" for login in tag_logins if login)
    if text and mentions:
        return f"{text}\n\n{mentions}"
    return text or mentions


def _identification_warnings(
    action: PlannedAction,
    observation: StudyObservation,
    login: str,
    target_name: str,
) -> tuple[str, ...]:
    warnings: list[str] = []
    current = observation.taxon
    if (
        (observation.quality_grade or "").casefold() == "research"
        and current is not None
        and current.taxon_id != action.taxon_id
    ):
        warnings.append(
            f"Research Grade as {current.name}: your ID will move it back to "
            "Needs ID until the other identifiers update theirs."
        )
    others_with_target = [
        ident
        for ident in observation.all_identifications
        if ident.current
        and ident.taxon is not None
        and ident.taxon.taxon_id == action.taxon_id
        and (ident.user_login or "").casefold() != (login or "").casefold()
    ]
    if not others_with_target:
        warnings.append(
            f"Nobody else has identified this as {target_name} yet; one ID can "
            "pull the community taxon to a coarser rank until others agree."
        )
    mine = next(
        (
            ident
            for ident in observation.all_identifications
            if ident.current
            and (ident.user_login or "").casefold() == (login or "").casefold()
            and ident.taxon is not None
        ),
        None,
    )
    if mine is not None:
        warnings.append(
            f"This replaces your current identification, {mine.taxon.name}."
        )
    return tuple(warnings)


def _already_commented(observation: StudyObservation, login: str, comment: str) -> bool:
    login_key = (login or "").casefold()
    return any(
        not existing.hidden
        and (existing.user_login or "").casefold() == login_key
        and contains_planned_comment(existing.body, comment)
        for existing in observation.comments
    )


def contains_planned_comment(body: str, comment: str) -> bool:
    """True when a posted body carries a plan row's comment.

    The reviewer can add @mentions, a greeting or a closing remark before
    submitting, so the whole body needn't match: treating an edited comment
    as missing would offer it for posting a second time. The planned text has
    to stand as its own sentence, though, not sit in the middle of another.
    """
    wanted = _fold_quotes(comment).split()
    if not wanted:
        return False
    text = _fold_quotes(body)
    pattern = r"\s+".join(re.escape(word) for word in wanted)
    for match in re.finditer(pattern, text):
        before = _trim_spaces(text[: match.start()])
        after = _trim_spaces(text[match.end() :])
        starts = (
            not before
            or before[-1] in "\n.!?:;,…)-–—"
            or before.split()[-1].startswith("@")
        )
        ends = not after or after[0] in "\n.!?:;,…(@-–—" or match[0][-1] in ".!?…"
        if starts and ends:
            return True
    return False


def _parse_row(row: Mapping[str, str], line: int) -> PlannedAction:
    observation_id = _parse_observation_id(row.get("observation_id", ""))
    if observation_id is None:
        raise ActionPlanError(
            f"Line {line}: observation_id {row.get('observation_id')!r} is not an "
            "observation number or URL."
        )
    action = (row.get("action") or ACTION_IDENTIFY).casefold()
    if action not in ACTIONS:
        raise ActionPlanError(
            f"Line {line}: action {action!r} must be identify or comment."
        )
    raw_taxon_id = row.get("taxon_id", "")
    if raw_taxon_id and not raw_taxon_id.isdecimal():
        raise ActionPlanError(
            f"Line {line}: taxon_id {raw_taxon_id!r} is not a number."
        )
    taxon_id = int(raw_taxon_id or 0)
    taxon_name = row.get("taxon_name", "")
    comment = row.get("comment", "")
    if action == ACTION_IDENTIFY and (taxon_id <= 0 or not taxon_name):
        raise ActionPlanError(
            f"Line {line}: an identify row needs both taxon_id and taxon_name."
        )
    if action == ACTION_COMMENT and not comment:
        raise ActionPlanError(f"Line {line}: a comment row needs comment text.")
    tag_text = row.get("tag_others", "").casefold()
    if tag_text not in _TRUE | _FALSE:
        raise ActionPlanError(
            f"Line {line}: tag_others {row.get('tag_others')!r} must be yes or no."
        )
    return PlannedAction(
        observation_id=observation_id,
        action=action,
        taxon_id=taxon_id,
        taxon_name=taxon_name,
        comment=comment,
        tag_others=tag_text in _TRUE,
        note=row.get("note", ""),
        line=line,
    )


def _parse_observation_id(text: str) -> Optional[int]:
    value = (text or "").strip()
    if value.isdecimal() and int(value) > 0:
        return int(value)
    match = _OBSERVATION_URL.search(value)
    if match:
        return int(match.group(1))
    return None


def _ancestry_ids(ancestry: str) -> set[int]:
    return {int(part) for part in (ancestry or "").split("/") if part.strip().isdigit()}


def normalize_name(text: str) -> str:
    """Case-, space- and quote-insensitive form for comparing names."""
    return " ".join(_fold_quotes(text).split())


def _trim_spaces(text: str) -> str:
    """Strip every kind of space (non-breaking too) but keep line breaks."""
    # Scanned from each end: a trailing-space regex retries at every position
    # of a long run of spaces inside the text.
    start, end = 0, len(text)
    while start < end and text[start].isspace() and text[start] != "\n":
        start += 1
    while end > start and text[end - 1].isspace() and text[end - 1] != "\n":
        end -= 1
    return text[start:end]


def _fold_quotes(text: str) -> str:
    return (text or "").replace("‘", "'").replace("’", "'").casefold()
