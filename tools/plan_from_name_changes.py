#!/usr/bin/env python3
"""Turn a list of name changes into action plans for the Identify window.

Usage:
    .venv/bin/python tools/plan_from_name_changes.py CHANGES.csv OUT_DIR --login YOU

CHANGES.csv has one row per new name:

    taxon_id,taxon_name,field_values,comment,followup_comment,tag_others,hold
    1234567,Lyophyllum elephantinum,Lyophyllum 'decastes-IN01'|L. sp. 'IN01',\
"Lyophyllum elephantinum per Smith et al. 2026 (doi:…).",,yes,418866131:sequence is odd

``field_values`` lists (``|``-separated) every value of Provisional Species
Name, Species Name Override or Barcode Inferred Species or Name that marks
an observation as this taxon: the temporary code, the old combination,
spelling variants. Matching is exact (case, spacing and quote style aside).

It only reads public iNaturalist data and writes four files in OUT_DIR:

* plan_sequence_backed.csv: observations whose name fields support the
  change. IDs with the comment (tagging conflicting identifiers if
  tag_others=yes), or a comment where your ID is already present but others
  hold the observation back.
* plan_sequence_backed_demotes.csv: the same, for observations that are now
  Research Grade as another taxon. Your ID drops them to Needs ID until the
  tagged identifiers update, so work through these deliberately.
* plan_unsequenced.csv: observations someone identified as the taxon with no
  sequence or name field. Plain IDs, to judge from the photos alone.
* hold.csv: observations to look at by hand, with the reason.

Open a plan in Observation Workbench with Identify > "Work through an action
plan…". Nothing is posted until you press Submit on each observation.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from observation_workbench.api.client import INatClient  # noqa: E402
from observation_workbench.services.action_plan import (  # noqa: E402
    ActionPlanError,
    write_action_plan,
)
from observation_workbench.services.name_change_planner import (  # noqa: E402
    build_name_change_plans,
    parse_name_changes,
    write_hold_report,
)

PER_PAGE = 200

PLANS_README = """\
How to use these files in Observation Workbench

Open ONE plan at a time with Action > Work through an action plan...
Each observation shows its photos and the planned action; press P to open
the pre-filled dialog, then Submit to post it or Cancel to skip it.

Work through them in this order:
  1. plan_sequence_backed.csv          sequence-backed IDs and comments
  2. plan_sequence_backed_demotes.csv  only once the evidence is confirmed:
                                       each ID drops a Research Grade
                                       observation to Needs ID for a while
  3. plan_unsequenced.csv              judge each from the photos; skip freely

hold.csv is not a plan. It lists observations to leave alone, with reasons.

Re-opening a plan is safe: rows already done show "Nothing to post".
"""


def fetch_all_observations(client: INatClient, params) -> list[dict]:
    """Every observation for ``params``, paged by id so large sets work."""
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
        page = client.get_observations(query, page=1, per_page=PER_PAGE)
        results = page.get("results") or []
        records.extend(results)
        if len(results) < PER_PAGE:
            return records
        id_above = max(int(r["id"]) for r in results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("changes", type=Path, help="name-changes CSV")
    parser.add_argument("out_dir", type=Path, help="folder for the plan files")
    parser.add_argument(
        "--login",
        required=True,
        help="your iNaturalist login, to skip observations you already identified",
    )
    args = parser.parse_args(argv)

    try:
        changes = parse_name_changes(args.changes.read_text(encoding="utf-8"))
    except (OSError, ActionPlanError) as exc:
        print(f"{args.changes}: {exc}", file=sys.stderr)
        return 2

    client = INatClient()
    try:
        plans = build_name_change_plans(
            changes,
            login=args.login,
            fetch_observations=lambda params: fetch_all_observations(client, params),
            fetch_taxa=lambda ids: client.get_taxa_by_ids(ids).get("results") or [],
            progress=lambda name: print(f"Searching {name}…", file=sys.stderr),
        )
    except ActionPlanError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    write_action_plan(args.out_dir / "plan_sequence_backed.csv", plans.sequence_backed)
    write_action_plan(args.out_dir / "plan_sequence_backed_demotes.csv", plans.demotes)
    write_action_plan(args.out_dir / "plan_unsequenced.csv", plans.unsequenced)
    write_hold_report(args.out_dir / "hold.csv", plans.hold)
    (args.out_dir / "README.txt").write_text(PLANS_README, encoding="utf-8")

    header = (
        "taxon",
        "found",
        "done",
        "casual",
        "seq ID",
        "demotes",
        "comment",
        "unseq",
        "hold",
    )
    rows = [
        (
            s.taxon_name,
            s.found,
            s.done,
            s.casual,
            s.sequence_backed,
            s.demotes,
            s.comments,
            s.unsequenced,
            s.held,
        )
        for s in plans.summaries
    ]
    width = max(len(header[0]), *(len(r[0]) for r in rows))
    print(f"{header[0]:<{width}}  " + "  ".join(f"{h:>7}" for h in header[1:]))
    for row in rows:
        print(f"{row[0]:<{width}}  " + "  ".join(f"{v:>7}" for v in row[1:]))
    print(
        f"\nWrote {len(plans.sequence_backed)} + {len(plans.demotes)} + "
        f"{len(plans.unsequenced)} plan rows "
        f"and {len(plans.hold)} holds to {args.out_dir.resolve()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
