"""DNA + Vision ID: how sure are we that a barcode's name belongs on its observation?

Qt-free and network-free. Two independent witnesses are compared:

* the DNA Barcode ITS sequence, named against MycoMap's validated references
  (:mod:`observation_workbench.services.mycomap_barcodes`), and
* MycoMap Vision's reading of the photos.

A sequence can be a perfect match for a species and still be the wrong name for the
observation (a swapped tube, a contaminant), which is what the photos catch. Every
adjustment to the score is kept as a :class:`ScoreLine`, so the window can show why.

``review_reasons`` hold an observation back for a person whatever its score is.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from observation_workbench.services.autovalidated_ids import (
    AUTOVALIDATION_COMMENT_MARKER,
    AUTOVALIDATOR_LOGIN,
    normalize_taxon_name,
)
from observation_workbench.services.mycomap_barcodes import name_kind, tidy_name
from observation_workbench.services.vision_bulk_id import gate_block_message

SOURCE_INAT = "inat"
SOURCE_MO = "mo"
SOURCE_LABELS = {SOURCE_INAT: "iNaturalist", SOURCE_MO: "Mushroom Observer"}

DEFAULT_CUTOFF = 85
DEFAULT_AUTO_COUNT = 25

FULL_IDENTITY = 99.8  # below this the score goes down
REVIEW_IDENTITY = 99.5  # below this a person decides
SHORT_BARCODE = 300


# ---------------------------------------------------------------------------
# What is known about one observation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Photo:
    photo_id: int
    urls: tuple[tuple[str, str], ...]  # (size label, url), best first
    attribution: str = ""


@dataclass(frozen=True)
class Remark:
    """A comment or an identification, as shown beside the photos."""

    login: str
    when: str = ""
    body: str = ""
    name: str = ""  # identifications only
    taxon_id: int = 0
    ancestry: tuple[int, ...] = ()
    current: bool = True
    disagreement: bool = False
    is_mine: bool = False

    @property
    def is_identification(self) -> bool:
        return bool(self.name)


@dataclass(frozen=True)
class Subject:
    """One observation from either site, in the shape the window shows."""

    source: str
    obs_id: int
    url: str
    uuid: str = ""
    observer: str = ""
    observed_on: str = ""
    place: str = ""
    current_name: str = ""
    current_taxon_id: int = 0
    current_ancestry: tuple[int, ...] = ()
    description: str = ""
    photos: tuple[Photo, ...] = ()
    remarks: tuple[Remark, ...] = ()
    sequences: tuple[str, ...] = ()
    # When the sequence was added (MO only; iNaturalist doesn't say).
    sequenced_at: str = ""
    # This find's own specimens in MycoMap ("inat:123", "mo:45").
    specimens: tuple[str, ...] = ()
    # Names people or MycoMap wrote in the observation's name fields.
    field_names: tuple[str, ...] = ()
    contested: bool = False  # "ID Update Needed" is Yes

    @property
    def my_identifications(self) -> tuple[Remark, ...]:
        return tuple(r for r in self.remarks if r.is_identification and r.is_mine and r.current)


@dataclass(frozen=True)
class Target:
    """The site's own record of the name to apply."""

    taxon_id: int
    name: str
    rank: str = ""
    ancestry: tuple[int, ...] = ()
    # iNaturalist needs an explicit disagreement to move an observation to a
    # coarser name.
    disagreement: bool | None = None


@dataclass(frozen=True)
class ScoreLine:
    label: str
    points: int


@dataclass(frozen=True)
class Assessment:
    score: int
    lines: tuple[ScoreLine, ...] = ()
    review_reasons: tuple[str, ...] = ()
    dna_name: str = ""
    vision_name: str = ""
    agrees: bool = False
    flagged: frozenset[int] = frozenset()  # indexes into Subject.remarks

    def automatic(self, cutoff: int) -> bool:
        return self.agrees and not self.review_reasons and self.score >= int(cutoff)

    def as_json(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "lines": [[line.label, line.points] for line in self.lines],
            "review_reasons": list(self.review_reasons),
            "dna_name": self.dna_name,
            "vision_name": self.vision_name,
            "agrees": self.agrees,
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "Assessment":
        return cls(
            score=int(raw.get("score") or 0),
            lines=tuple(ScoreLine(str(a), int(b)) for a, b in raw.get("lines") or ()),
            review_reasons=tuple(str(r) for r in raw.get("review_reasons") or ()),
            dna_name=str(raw.get("dna_name") or ""),
            vision_name=str(raw.get("vision_name") or ""),
            agrees=bool(raw.get("agrees")),
        )


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

_BARE_CODE = re.compile(r"^([A-Z][a-z]+) sp[-. ]+([A-Z]+[A-Za-z]*-?\d+[a-z]?)$")
_GROUP_LABEL = re.compile(r"(?<!\bsp)-[a-z]{2}\d{2}$")


def clean_name(name: str) -> str:
    """One spelling for a name, whichever of the sources wrote it."""
    text = " ".join(str(name or "").split())
    bare = _BARE_CODE.match(text)
    if bare:
        text = f"{bare[1]} sp. '{bare[2]}'"
    # Vision's internal groups of one species ("Amanita muscaria-ca02").
    return tidy_name(_GROUP_LABEL.sub("", text))


def name_key(name: str) -> str:
    return normalize_taxon_name(clean_name(name))


def _binomial_key(name: str) -> str:
    """The species a variety or subspecies belongs to; other names unchanged."""
    cleaned = clean_name(name)
    if name_kind(cleaned) == "species":
        return " ".join(name_key(cleaned).split()[:2])
    return name_key(cleaned)


def same_name(a: str, b: str) -> bool:
    return bool(name_key(a)) and name_key(a) == name_key(b)


def genus_of(name: str) -> str:
    words = clean_name(name).split()
    return words[0].casefold() if words else ""


def dna_best(dna: Mapping[str, Any]) -> Mapping[str, Any]:
    """The barcode's name record, or the closest one when it has no clear name."""
    if dna.get("status") == "named":
        return dna
    others = dna.get("others") or ()
    return others[0] if others else {}


def vision_names(result: Mapping[str, Any], rank: str) -> list[tuple[str, float]]:
    ranks = result.get("ranks") if isinstance(result, Mapping) else None
    values = ranks.get(rank) if isinstance(ranks, Mapping) else None
    names = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, Mapping) or not str(value.get("name") or "").strip():
            continue
        try:
            confidence = float(value.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        names.append((clean_name(str(value["name"])), max(0.0, min(1.0, confidence))))
    return names


# ---------------------------------------------------------------------------
# What other people said
# ---------------------------------------------------------------------------

# "ITS" only in capitals, or every "its" in a comment would count.
_SEQUENCE = r"(?:sequences?|sequencing|barcodes?|dna|(?-i:ITS)|secuencias?|adn)"
_TROUBLE = (
    r"(?<!\bno )(?:wrong|errors?|incorrect\w*|problem\w*|issues?|swap\w*|switch\w*|mix(?:ed)?[- ]?up"
    r"|mislabel\w*|mismatch\w*|suspicious|suspect\w*|unreliable|bad|poor|messy|mistake\w*"
    r"|do(?:es)?\s?n[o'’]?t\s+(?:match|belong|fit|agree|correspond)|does not (?:match|belong|fit)"
    r"|(?:can(?:no|')?t|cannot|can’t) be|not (?:of |from )?this|different (?:specimen|collection|mushroom|fungus)"
    r"|equivocad\w*|incorrect\w*|no (?:coincide|corresponde))"
)
_SEQUENCE_TROUBLE = re.compile(
    rf"\bcontamin\w*|\b(?:tube|sample|specimen|lab|label)\s+(?:swap|mix[- ]?up|error|switch)"
    rf"|\bmis-?match\w*|\bmix(?:ed)?[- ]up\b|\bmislabel\w*|\bre-?sequenc\w*"
    rf"|\bwrong (?:tube|sample|specimen|sequence|barcode|dna)\b"
    rf"|\b{_SEQUENCE}\b(?:\W+[\w'’]+){{0,8}}?\W+{_TROUBLE}"
    rf"|\b{_TROUBLE}(?:\W+[\w'’]+){{0,5}}?\W+{_SEQUENCE}\b",
    re.IGNORECASE,
)
_BINOMIAL = re.compile(
    r"\b([A-Z][a-z]{2,})\s+((?:sp\.?\s*)?['\"“‘][^'\"”’]{2,40}['\"”’]|[a-z][a-z-]{3,})"
)


_ONLY_A_NAME = re.compile(
    _BINOMIAL.pattern + r"(?:\s+(?:var|subsp|ssp|f)\.\s+[a-z-]+)?\.?"
)


def is_autovalidation(remark: Remark) -> bool:
    """MycoMap's autovalidation comment: its usual sentence, or just the name."""
    if remark.is_identification or remark.login.casefold() != AUTOVALIDATOR_LOGIN:
        return False
    body = remark.body.strip()
    return AUTOVALIDATION_COMMENT_MARKER in body.casefold() or bool(
        _ONLY_A_NAME.fullmatch(body)
    )


def mentions_sequence_trouble(text: str) -> bool:
    return bool(_SEQUENCE_TROUBLE.search(text or ""))


def names_in(text: str, is_known_name: Callable[[str], bool]) -> list[str]:
    """Scientific names in free text. ``is_known_name`` keeps "This looks" out."""
    found = []
    for match in _BINOMIAL.finditer(text or ""):
        name = clean_name(f"{match[1]} {match[2]}")
        if (name_kind(name) == "provisional" or is_known_name(name)) and name not in found:
            found.append(name)
    return found


def _when(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace(" UTC", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _compatible(remark: Remark, name: str, target: Target | None) -> bool:
    """The identification supports the name, or is just coarser or finer than it."""
    if same_name(remark.name, name):
        return True
    if remark.disagreement:
        return False
    if target and remark.taxon_id:
        if remark.taxon_id == target.taxon_id or remark.taxon_id in target.ancestry:
            return True
        if target.taxon_id in remark.ancestry:
            return True
    if _binomial_key(remark.name) == _binomial_key(name):
        return True
    return " " not in remark.name.strip() and remark.name.strip().casefold() == genus_of(name)


@dataclass
class _Discussion:
    trouble: list[int] = field(default_factory=list)
    other_names: list[int] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)


def read_discussion(
    subject: Subject,
    name: str,
    target: Target | None,
    is_known_name: Callable[[str], bool],
) -> _Discussion:
    """Find doubts about the sequence, and other names proposed since it was read.

    "Since" is MycoMap's autovalidation comment, or on Mushroom Observer the day the
    sequence was added. Earlier names don't count: people were guessing without DNA.
    """
    result = _Discussion()
    validated = [
        when
        for remark in subject.remarks
        if is_autovalidation(remark)
        and (when := _when(remark.when)) is not None
    ]
    since = max(validated, default=_when(subject.sequenced_at))
    for index, remark in enumerate(subject.remarks):
        if remark.login.casefold() == AUTOVALIDATOR_LOGIN:
            continue
        if mentions_sequence_trouble(remark.body):
            result.trouble.append(index)
        if since is None or remark.is_mine:
            continue
        when = _when(remark.when)
        if when is None or when <= since:
            continue
        proposed = [n for n in names_in(remark.body, is_known_name) if _binomial_key(n) != _binomial_key(name)]
        if remark.is_identification and remark.current and not _compatible(remark, name, target):
            proposed.insert(0, remark.name)
        if proposed:
            result.other_names.append(index)
            result.examples.append(proposed[0])
    return result


# ---------------------------------------------------------------------------
# The score
# ---------------------------------------------------------------------------


def assess(
    subject: Subject,
    dna: Mapping[str, Any],
    vision: Mapping[str, Any],
    target: Target | None,
    *,
    target_problem: str = "",
    is_known_name: Callable[[str], bool] = lambda _name: False,
) -> Assessment:
    """Score 0-100: how sure we are that the barcode's name fits this observation.

    ``dna`` is :func:`mycomap_barcodes.lookup`'s answer, with ``its`` (5.8S found),
    ``ambiguous`` (share of ambiguous bases) and ``conflicts`` (names that the
    observation's other ITS sequences got) added by the engine.
    """
    lines: list[ScoreLine] = []
    reasons: list[str] = []

    def add(label: str, points: float) -> None:
        lines.append(ScoreLine(label, round(points)))

    best = dna_best(dna)
    name = clean_name(str(best.get("name") or ""))
    species = vision_names(vision, "species")
    genera = vision_names(vision, "genus")
    top = species[0] if species else ("", 0.0)
    agrees = False

    # 1. Do the photos support the barcode's name?
    blocked = gate_block_message(vision) if isinstance(vision, Mapping) else ""
    position = next(
        (i for i, (n, _c) in enumerate(species) if _binomial_key(n) == _binomial_key(name)),
        None,
    ) if name else None
    if not name:
        add("The barcode has no name in MycoMap", 0)
    elif blocked:
        add(f"Vision: {blocked}", 10)
        reasons.append("Vision couldn't confirm that the photos show a fungus")
    elif position == 0:
        agrees = True
        add(f"Vision's first choice is the barcode's name ({top[1]:.0%})", 85 + 15 * top[1])
    elif position is not None:
        confidence = species[position][1]
        add(f"Vision lists the barcode's name #{position + 1} ({confidence:.0%})", 55 + 25 * confidence)
        reasons.append(f"Vision's first choice is {top[0]}, not {name}")
    else:
        genus = next((c for n, c in genera if n.casefold() == genus_of(name)), None)
        if genus is not None:
            add(f"Vision agrees only on the genus ({genus:.0%})", 30 + 20 * genus)
        else:
            add("Vision sees something else in the photos", 5)
        reasons.append(
            f"Vision's first choice is {top[0]}, not {name}" if top[0] else "Vision has no name for these photos"
        )

    # 2. How good is the barcode's own match?
    identity = float(best.get("identity") or 0.0)
    status = dna.get("status")
    if status == "none":
        reasons.append(
            f"Nothing in MycoMap within 1% of this barcode (closest: {name}, {identity:.1f}%)"
            if name
            else "The barcode matches nothing in MycoMap"
        )
    elif status == "mixed":
        others = ", ".join(str(n.get("name")) for n in (dna.get("others") or ())[:3])
        add("The barcode matches several names", -30)
        reasons.append(f"The barcode matches several names about equally: {others}")
    if name:
        if identity < REVIEW_IDENTITY:
            add(f"Best match with another specimen is only {identity:.2f}%", -30)
            if status == "named":
                reasons.append(f"The best match is below {REVIEW_IDENTITY}% ({identity:.2f}%)")
        elif identity < FULL_IDENTITY:
            span = (FULL_IDENTITY - identity) / (FULL_IDENTITY - REVIEW_IDENTITY)
            add(f"Best match with another specimen is {identity:.2f}%", -(6 + 6 * span))
        votes, total = int(best.get("votes") or 0), int(dna.get("total") or 0)
        if status == "named" and votes < 2:
            add("Only one other specimen has this name", -8)
        if status == "named" and total > votes:
            add(f"{total - votes} of {total} close matches have another name", -40 * (1 - votes / total))
        if name_kind(name) in {"genus", "group"}:
            reasons.append(f"The barcode's name isn't a species: {name}")
    if not dna.get("its", True):
        add("No 5.8S gene in the sequence, so it may not be ITS", -25)
        reasons.append("The sequence couldn't be confirmed as ITS")
    if 0 < int(dna.get("length") or 0) < SHORT_BARCODE:
        add(f"Short barcode ({dna['length']} bases)", -8)
    if float(dna.get("ambiguous") or 0.0) > 0.02:
        add(f"{float(dna['ambiguous']):.0%} of the bases are ambiguous", -8)
    conflicts = [n for n in dna.get("conflicts") or () if not same_name(n, name)]
    if conflicts:
        add("Another ITS sequence here has a different name", -35)
        reasons.append(f"Another ITS sequence on this observation is {conflicts[0]}")

    # 3. Has anyone doubted it?
    discussion = read_discussion(subject, name, target, is_known_name)
    if discussion.trouble:
        add("A comment questions the sequence", -45)
        reasons.append("A comment questions the sequence")
    if discussion.other_names:
        add(f"Another name was proposed after the sequence ({discussion.examples[0]})", -35)
    if subject.contested:
        add("“ID Update Needed” is Yes", -40)
        reasons.append("The observation is marked “ID Update Needed”")
    different = [n for n in subject.field_names if name and _binomial_key(n) != _binomial_key(name)]
    if different:
        add(f"A name field on the observation says {different[0]}", -25)

    # 4. Things only a person should settle.
    mine = subject.my_identifications
    if mine:
        reasons.append("You already identified this as " + ", ".join(r.name for r in mine))
    if name and target is None:
        reasons.append(target_problem or f"{name} isn't on {SOURCE_LABELS[subject.source]}")
    elif target is not None and target.disagreement:
        reasons.append(f"This would disagree with the more specific {subject.current_name}")

    score = max(0, min(100, sum(line.points for line in lines)))
    return Assessment(
        score=score,
        lines=tuple(lines),
        review_reasons=tuple(dict.fromkeys(reasons)),
        dna_name=name,
        vision_name=top[0],
        agrees=agrees,
        flagged=frozenset(discussion.trouble) | frozenset(discussion.other_names),
    )


def suggested_names(dna: Mapping[str, Any], vision: Mapping[str, Any], limit: int = 6) -> list[str]:
    """Names to offer as one-click alternatives: the barcode's, then Vision's."""
    names = [str(dna_best(dna).get("name") or "")]
    names += [str(n.get("name") or "") for n in dna.get("others") or ()][:2]
    names += [n for n, _c in vision_names(vision, "species")]
    unique: dict[str, str] = {}
    for name in names:
        cleaned = clean_name(name)
        if cleaned and name_kind(cleaned) != "group":
            unique.setdefault(name_key(cleaned), cleaned)
    return list(unique.values())[:limit]
