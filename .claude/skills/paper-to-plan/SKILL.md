---
name: paper-to-plan
description: Turn a taxonomic paper (new combinations, synonymies, new species, rank changes, type sequences matched to provisional codes) into Observation Workbench action plans for voting on iNaturalist. Use when the user gives a paper or a list of name changes and wants the affected iNaturalist observations identified, voted on, commented on, or brought to Research Grade.
---

# Paper → action plans

The goal is a reviewed `name_changes.csv`. `tools/plan_from_name_changes.py`
turns that file into plan CSVs that the user works through by hand in the
Identify window. **Never post to iNaturalist yourself.** Every request here is
a read. The user presses Submit on each observation after looking at the photos.

## Procedure

1. **List what the paper concludes, per name.**
   - Record the new name, and what the type sequence was matched to: the
     basionym, an older combination, or a temporary code such as
     `Lyophyllum sp. 'decastes-IN01'`.
   - Record the accession numbers and the full citation with DOI.
   - Copy every caveat in the paper's own words: "only the Idaho collection is a
     near-identical match", "4 bp away, conspecificity not asserted", "known only
     near Michigan".
   - Skip names the paper only lectotypifies or leaves unresolved. Those are for
     curators, not votes. List them for the user.

2. **Confirm the curation is done before planning.**
   - Each new name must be an active iNat taxon. Record its taxon ID.
   - The old names and codes should be inactive, with the swaps already done.
   - If they aren't, stop and tell the user to ask a curator. Votes cast before
     a swap get moved or orphaned.

3. **Survey the field values people actually typed.**
   - Run `.venv/bin/python .claude/skills/paper-to-plan/scripts/survey_field_values.py`
     with each new name, its taxon ID and every alias: basionym, old
     combinations, temporary code.
   - Values marked `=` already match. Unmarked values are either other spellings
     of the same thing, which go in `field_values`, or evidence pointing
     elsewhere, which stays out and gets held.
   - Matching is exact apart from case, spacing and quote style. Never use
     prefix or stem matching: it pulls in neighbouring codes.

4. **Write `name_changes.csv`.**
   - Columns: `taxon_id, taxon_name, field_values, comment, followup_comment,
     tag_others, photo_ids, hold`.
   - **`comment`:** state only what the paper says, then the citation. Example:
     "Clitocybe elephantina isotype (MICH:10138, ITS2 PZ573068) matches
     Lyophyllum sp. 'decastes-IN01'; recombined as Lyophyllum elephantinum.
     <citation>". Never claim "your sequence matches the type" unless that is
     literally true.
   - **`hold`:** every caveat from step 1 becomes `obs_id:reason` entries for the
     observations it affects.
     - Also pin any observation the user has already decided to leave alone, so
       a regeneration cannot move it into a plan.
     - For a code the paper only partly accepts, leave the code out of
       `field_values` and pin the observations it should not cover.
   - **`photo_ids=no`:** use this for taxa that can't be identified from photos
     (cryptic species, anything the paper separates only by sequence). Their
     unsequenced observations then go to the hold list.
   - **`tag_others`:** per name, with the volume in mind (step 5).
   - `examples/taxonomic_housekeeping_I_name_changes.csv` is a finished example.

5. **Generate the plans, then check them before reporting.**
   - Run:
     `.venv/bin/python tools/plan_from_name_changes.py name_changes.csv OUT_DIR --login LOGIN`
   - Then run the dry run:
     `.venv/bin/python .claude/skills/paper-to-plan/scripts/dry_run_plans.py --login LOGIN OUT_DIR/plan_*.csv`.
     It loads each plan through the app's own code.
   - Check every plan observation loads.
   - Check no sequence-backed row is an explicit disagreement, unless the target
     really is an ancestor of the current taxon.
   - Report @mentions per login. If one person would be tagged on many
     observations, say so and suggest a direct message or `tag_others=no`.
   - Compare counts with expectations and explain every jump. For example, a
     second pass on Taxonomic Housekeeping I found 41 extra Rhizocybe americana.
     Their Species Name Override was "Rhizocybe vermicularis subsp. americanus",
     a spelling the first survey had not searched.
   - If the user has earlier lists, diff the new plans against them, and confirm
     nothing on the hold list landed in a plan.

6. **Show the user before they vote.**
   - Show the drafted `name_changes.csv`, the summary table, `hold.csv` and
     anything surprising.
   - Treat `plan_sequence_backed_demotes.csv` as a deliberate, later step. Those
     observations are Research Grade as another taxon now, and each vote demotes
     one to Needs ID. Suggest confirming the evidence with the authors or the
     person who set the fields first.

7. **Regenerate later.** After tagged identifiers respond, run step 5 again.
   Finished observations drop out, new ones appear, and pinned holds stay held.

## How the user works through the plans

- Open **one CSV at a time** with **Action → Work through an action plan…**.
  Sign-in is required.
- The order:
  1. `plan_sequence_backed.csv`.
  2. `plan_sequence_backed_demotes.csv`, only after the evidence is confirmed.
  3. `plan_unsequenced.csv`, judged from photos and skipped freely.
- `hold.csv` is a report, not a plan. Don't open it in the app.
- In the Identify window: look at the photos and the banner, press **P** for the
  pre-filled Add ID or Comment dialog, then **Submit** or **Cancel**.
- Nothing posts without Submit, and there is no "apply all".

## Files

| Path | What it does |
|---|---|
| `scripts/survey_field_values.py` | Read-only. Lists the distinct name-field values for each name, with counts and whether each matches an alias. |
| `scripts/dry_run_plans.py` | Read-only. Evaluates plans as the Identify window would. |
| `tools/plan_from_name_changes.py` (repo) | The generator. The README section "Building plans for a name change" covers it. |
| `examples/taxonomic_housekeeping_I_name_changes.csv` | Worked example. |

Use the client's generic User-Agent and its shared rate limiter. Keep the
user's login out of API requests: it is only used locally to recognise their
own IDs. iNat rate-limits per IP, and the user may be running the app at the
same time, so keep surveys to the names that need them.
