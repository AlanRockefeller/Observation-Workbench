#!/usr/bin/env python3
"""List every name-field value on observations touched by a name change.

Read-only. Use it to choose the ``field_values`` column of name_changes.csv:
the generator matches those values exactly, so you need the spellings people
actually typed into Provisional Species Name, Species Name Override and
Barcode Inferred Species or Name.

Usage (one name):
    .venv/bin/python .claude/skills/paper-to-plan/scripts/survey_field_values.py \\
        --name "Rhizocybe americana" --taxon-id 1725945 \\
        --alias "Clitocybe vermicularis subsp. americana" \\
        --alias "Rhizocybe vermicularis subsp. americanus"

Usage (several names): a CSV with columns new_name, taxon_id, aliases
(aliases separated by ``|``: basionyms, old combinations, temporary codes):
    .venv/bin/python .claude/skills/paper-to-plan/scripts/survey_field_values.py names.csv

Discovery, per name:
* observations with an identification of the new taxon (``ident_taxon_id``),
  and of any taxon whose exact name is an alias (inactive ones included);
* observations whose name fields equal the new name or an alias, in both
  straight and curly quote spellings.

For each name it prints every distinct value of the three fields across those
observations, with a count, the fields it appears in, a sample observation,
and ``=`` when it already matches the new name or a supplied alias. Values
without ``=`` are either other spellings to add, or evidence pointing
elsewhere (which the generator will hold).
"""

from __future__ import annotations

import argparse
import csv
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))

from observation_workbench.services.action_plan import normalize_name  # noqa: E402

NAME_FIELDS = (
    "Provisional Species Name",
    "Species Name Override",
    "Barcode Inferred Species or Name",
)
SHORT_FIELD = {
    "Provisional Species Name": "PSN",
    "Species Name Override": "Override",
    "Barcode Inferred Species or Name": "Barcode",
}
PER_PAGE = 200


@dataclass(frozen=True)
class SurveyEntry:
    new_name: str
    taxon_id: int | None = None
    aliases: tuple[str, ...] = ()


@dataclass
class FieldValue:
    value: str
    count: int = 0
    fields: set[str] = field(default_factory=set)
    sample_id: int = 0
    known: bool = False


@dataclass
class SurveyResult:
    entry: SurveyEntry
    observations: int
    values: list[FieldValue]


def quote_variants(text: str) -> list[str]:
    """The text with straight and with curly single quotes (deduplicated)."""
    straight = text.replace("‘", "'").replace("’", "'")
    curly = straight
    while "'" in curly:  # pair them up: ‘…’
        curly = curly.replace("'", "‘", 1).replace("'", "’", 1)
    return list(dict.fromkeys((text, straight, curly)))


def field_value(raw: Mapping, name: str) -> str:
    for item in raw.get("ofvs") or []:
        if not isinstance(item, dict):
            continue
        label = item.get("name") or (item.get("observation_field") or {}).get("name")
        if str(label or "").casefold() == name.casefold():
            return str(item.get("value") or "").strip()
    return ""


def survey(
    entry: SurveyEntry,
    fetch_observations: Callable[[Mapping[str, str]], Iterable[dict]],
    find_taxon_ids: Callable[[str], Sequence[int]] | None = None,
) -> SurveyResult:
    """Collect and tally the name-field values for one new name."""
    names = (entry.new_name, *entry.aliases)
    known = {normalize_name(n) for n in names}
    queries: list[dict[str, str]] = []
    taxon_ids = [entry.taxon_id] if entry.taxon_id else []
    if find_taxon_ids is not None:
        for alias in entry.aliases:
            taxon_ids.extend(find_taxon_ids(alias))
    for taxon_id in dict.fromkeys(taxon_ids):
        queries.append({"ident_taxon_id": str(taxon_id)})
    for name in names:
        for spelling in quote_variants(name):
            for field_name in NAME_FIELDS:
                queries.append({f"field:{field_name}": spelling})

    records: dict[int, dict] = {}
    seen_queries: set[tuple] = set()
    for params in queries:
        key = tuple(sorted(params.items()))
        if key in seen_queries:
            continue
        seen_queries.add(key)
        for raw in fetch_observations(params):
            if isinstance(raw, dict) and raw.get("id"):
                records.setdefault(int(raw["id"]), raw)

    tally: dict[str, FieldValue] = {}
    for obs_id, raw in sorted(records.items()):
        for field_name in NAME_FIELDS:
            value = field_value(raw, field_name)
            if not value:
                continue
            entry_value = tally.setdefault(value, FieldValue(value, sample_id=obs_id))
            entry_value.count += 1
            entry_value.fields.add(SHORT_FIELD[field_name])
            entry_value.known = normalize_name(value) in known
    values = sorted(tally.values(), key=lambda v: (-v.count, v.value))
    return SurveyResult(entry, len(records), values)


def format_result(result: SurveyResult) -> str:
    entry = result.entry
    lines = [
        f"== {entry.new_name}"
        + (f" (taxon {entry.taxon_id})" if entry.taxon_id else "")
        + f": {result.observations} observations, {len(result.values)} distinct values",
    ]
    for value in result.values:
        mark = "=" if value.known else " "
        lines.append(
            f"  {mark} {value.count:5d}  {value.value}  "
            f"[{', '.join(sorted(value.fields))}]  e.g. {value.sample_id}"
        )
    return "\n".join(lines)


def _read_entries(path: Path) -> list[SurveyEntry]:
    entries = []
    with path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            row = {
                (k or "").strip().casefold(): (v or "").strip() for k, v in row.items()
            }
            if not row.get("new_name"):
                continue
            taxon = row.get("taxon_id", "")
            entries.append(
                SurveyEntry(
                    row["new_name"],
                    int(taxon) if taxon.isdigit() else None,
                    tuple(
                        a.strip()
                        for a in row.get("aliases", "").split("|")
                        if a.strip()
                    ),
                )
            )
    return entries


def main(argv: list[str] | None = None) -> int:
    from observation_workbench.api.client import INatClient

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "csv", nargs="?", type=Path, help="CSV: new_name,taxon_id,aliases"
    )
    parser.add_argument("--name", help="new name (instead of a CSV)")
    parser.add_argument("--taxon-id", type=int)
    parser.add_argument("--alias", action="append", default=[])
    parser.add_argument(
        "--no-taxon-lookup",
        action="store_true",
        help="don't look up old names as iNat taxa",
    )
    args = parser.parse_args(argv)
    if args.csv:
        entries = _read_entries(args.csv)
    elif args.name:
        entries = [SurveyEntry(args.name, args.taxon_id, tuple(args.alias))]
    else:
        parser.error("give a CSV or --name")

    client = INatClient()

    def fetch(params: Mapping[str, str]) -> list[dict]:
        records: list[dict] = []
        id_above = 0
        while True:
            query = {
                **params,
                "verifiable": "any",
                "order_by": "id",
                "order": "asc",
                "id_above": str(id_above),
            }
            results = (
                client.get_observations(query, page=1, per_page=PER_PAGE).get("results")
                or []
            )
            records.extend(results)
            if len(results) < PER_PAGE:
                return records
            id_above = max(int(r["id"]) for r in results)

    def find_taxon_ids(name: str) -> list[int]:
        data = client._get("/taxa", {"q": name, "is_active": "any", "per_page": 30})
        return [
            int(t["id"])
            for t in data.get("results") or []
            if normalize_name(t.get("name", "")) == normalize_name(name)
        ]

    for entry in entries:
        print(f"Surveying {entry.new_name}…", file=sys.stderr)
        result = survey(entry, fetch, None if args.no_taxon_lookup else find_taxon_ids)
        print(format_result(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
