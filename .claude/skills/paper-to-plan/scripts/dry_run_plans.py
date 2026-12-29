#!/usr/bin/env python3
"""Read-only dry run of action plans, through the Identify window's own code.

Loads each plan with load_action_plan, checks its taxa with
validate_plan_taxa, builds the same Identify session the app builds, and
evaluates every row against the observations as they are now. Prints, per
plan: row states, any row that would be marked as an explicit disagreement,
@mentions per login, and the warnings the banner would show. Posts nothing.

Usage:
    .venv/bin/python .claude/skills/paper-to-plan/scripts/dry_run_plans.py \\
        --login YOUR_LOGIN plans/plan_sequence_backed.csv [more plans…]
"""

from __future__ import annotations

import argparse
import collections
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPO))

from observation_workbench.api.client import INatClient  # noqa: E402
from observation_workbench.services.action_plan import (  # noqa: E402
    ActionPlanError,
    EmptyActionPlanError,
    evaluate_planned_action,
    load_action_plan,
    validate_plan_taxa,
)
from observation_workbench.services.identify_presets import id_list_url  # noqa: E402
from observation_workbench.services.identify_session import (  # noqa: E402
    IdentifyQueryPlan,
    load_identify_session,
)


def dry_run(client: INatClient, login: str, path: Path) -> None:
    plan = load_action_plan(path)
    plan = validate_plan_taxa(
        plan, lambda ids: client.get_taxa_by_ids(ids).get("results") or []
    )
    query = IdentifyQueryPlan(
        params=(("id", ",".join(str(i) for i in plan.observation_ids)),),
        sources=("dry run",),
        session_limit=len(plan.actions),
        prefetch_radius=0,
        source_kind="action_plan",
        display_url=id_list_url(plan.observation_ids),
    )
    session = load_identify_session(client, query)
    loaded = {item.observation_id: item.observation for item in session.items}
    states: collections.Counter[str] = collections.Counter()
    tags: collections.Counter[str] = collections.Counter()
    warnings: collections.Counter[str] = collections.Counter()
    disagree: list[int] = []
    missing: list[int] = []
    for action in plan.actions:
        observation = loaded.get(action.observation_id)
        if observation is None:
            missing.append(action.observation_id)
            continue
        evaluation = evaluate_planned_action(
            action, observation, login, plan.taxa.get(action.taxon_id)
        )
        states[f"{action.action}:{evaluation.state}"] += 1
        if evaluation.disagreement:
            disagree.append(action.observation_id)
        tags.update(evaluation.tag_logins)
        for warning in evaluation.warnings:
            warnings[warning.split(":")[0][:70]] += 1

    print(f"\n== {path.name}: {len(plan.actions)} rows, {len(loaded)} loaded")
    if missing:
        print(f"  NOT LOADED (deleted or hidden): {missing}")
    print(f"  states: {dict(states)}")
    print(f"  explicit disagreement on: {disagree or 'none'}")
    print(f"  @mentions: {sum(tags.values())} in total")
    for login_name, count in tags.most_common():
        print(f"    {count:4d}  {login_name}")
    print("  warnings:")
    for text, count in warnings.most_common():
        print(f"    {count:4d}  {text}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("plans", nargs="+", type=Path)
    parser.add_argument("--login", required=True, help="your iNaturalist login")
    args = parser.parse_args(argv)
    client = INatClient()
    failed = False
    for path in args.plans:
        try:
            dry_run(client, args.login, path)
        except EmptyActionPlanError:
            # The generator writes every plan file, even with nothing to plan.
            print(f"\n== {path.name}: no rows")
        except (ActionPlanError, OSError, UnicodeDecodeError) as exc:
            failed = True
            print(f"\n== {path.name}: NOT USABLE\n{exc}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
