import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from observation_workbench.models import (
    StudyComment,
    StudyIdentification,
    StudyObservation,
    StudyTaxon,
)
from observation_workbench.services.action_plan import (
    ActionPlanError,
    EmptyActionPlanError,
    PlannedAction,
    contains_planned_comment,
    evaluate_planned_action,
    load_action_plan,
    parse_action_plan,
    validate_plan_taxa,
    write_action_plan,
)

# Agaricales 47160 > Lyophyllaceae 1 > Lyophyllum 2 > L. decastes 3 / L. elephantinum 4
GENUS = StudyTaxon(2, "Lyophyllum", rank="genus", ancestry="47160/1")
DECASTES = StudyTaxon(3, "Lyophyllum decastes", rank="species", ancestry="47160/1/2")
ELEPHANTINUM = StudyTaxon(
    4, "Lyophyllum elephantinum", rank="species", ancestry="47160/1/2"
)
ME = "alan_rockefeller"


def ident(user, taxon, *, current=True, disagreement=None):
    return StudyIdentification(
        ident_id=hash((user, taxon.taxon_id)) & 0xFFFF,
        taxon=taxon,
        user_login=user,
        current=current,
        disagreement=disagreement,
    )


def observation(*idents, taxon=DECASTES, grade="needs_id", comments=()):
    return StudyObservation(
        obs_id=10,
        observer_login="observer",
        taxon=taxon,
        quality_grade=grade,
        all_identifications=list(idents),
        comments=list(comments),
    )


IDENTIFY = PlannedAction(
    observation_id=10,
    taxon_id=4,
    taxon_name="Lyophyllum elephantinum",
    comment="Type sequence matches 'decastes-IN01'.",
    tag_others=True,
)


class ParseActionPlanTests(unittest.TestCase):
    def test_parses_rows_urls_defaults_and_round_trips(self):
        plan = parse_action_plan(
            "observation_id,action,taxon_id,taxon_name,comment,tag_others,note\n"
            "123,identify,4,Lyophyllum elephantinum,See paper,yes,sequenced\n"
            "https://www.inaturalist.org/observations/456,comment,4,,Please update,no,\n"
            "\n",
            name="lyo",
        )
        self.assertEqual(plan.observation_ids, (123, 456))
        first, second = plan.actions
        self.assertTrue(first.is_identification and first.tag_others)
        self.assertEqual((first.note, first.line), ("sequenced", 2))
        self.assertEqual(second.action, "comment")
        self.assertFalse(second.tag_others)
        self.assertEqual(plan.position_of(456), 2)
        self.assertIsNone(plan.action_for(999))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "round.csv"
            write_action_plan(path, plan.actions)
            again = load_action_plan(path)
        self.assertEqual(again.name, "round")
        self.assertEqual(
            [
                (a.observation_id, a.action, a.taxon_id, a.comment, a.tag_others)
                for a in again.actions
            ],
            [
                (a.observation_id, a.action, a.taxon_id, a.comment, a.tag_others)
                for a in plan.actions
            ],
        )

    def test_action_defaults_to_identify_and_header_is_case_insensitive(self):
        plan = parse_action_plan(
            "﻿Observation_ID,Taxon_ID,Taxon_Name\n7,4,Lyophyllum elephantinum\n"
        )
        self.assertEqual(plan.actions[0].action, "identify")

    def test_collects_every_problem(self):
        with self.assertRaises(ActionPlanError) as caught:
            parse_action_plan(
                "observation_id,action,taxon_id,taxon_name,comment,tag_others,colour\n"
                "abc,identify,4,X,,,\n"
                "5,identify,,,,,\n"
                "6,comment,,,,,\n"
                "7,vote,4,X,,,\n"
                "8,identify,4,X,,maybe,\n"
                "9,identify,4,X,,,\n"
                "9,identify,4,X,,,\n"
            )
        message = str(caught.exception)
        for expected in (
            "Unknown column(s): colour",
            "Line 2: observation_id 'abc'",
            "Line 3: an identify row needs both",
            "Line 4: a comment row needs comment text",
            "Line 5: action 'vote'",
            "Line 6: tag_others 'maybe'",
            "Line 8: observation 9 is already planned on line 7",
        ):
            self.assertIn(expected, message)

    def test_hold_report_is_refused_with_an_explanation(self):
        with self.assertRaises(ActionPlanError) as ctx:
            parse_action_plan(
                "observation_id,taxon_name,reason\n5,Foo bar,odd sequence\n",
                name="hold",
            )
        self.assertIn("hold report", str(ctx.exception))

    def test_requires_observation_id_header_and_rows(self):
        with self.assertRaisesRegex(ActionPlanError, "observation_id column"):
            parse_action_plan("id,taxon\n1,2\n")
        with self.assertRaisesRegex(EmptyActionPlanError, "no rows"):
            parse_action_plan("observation_id\n")

    def test_unquoted_comma_is_reported_instead_of_cutting_the_comment(self):
        header = "observation_id,taxon_id,taxon_name,comment\n"
        with self.assertRaisesRegex(ActionPlanError, "Line 2: more cells"):
            parse_action_plan(header + "5,10,Aus bus,per Smith, 2026 (doi)\n")
        quoted = parse_action_plan(header + '5,10,Aus bus,"per Smith, 2026 (doi)"\n')
        self.assertEqual(quoted.actions[0].comment, "per Smith, 2026 (doi)")
        # Blank trailing cells, as spreadsheets write them, are harmless.
        padded = parse_action_plan(header + "5,10,Aus bus,fine,,\n")
        self.assertEqual(padded.actions[0].comment, "fine")

    def test_repeated_and_unnamed_columns_are_reported(self):
        with self.assertRaisesRegex(
            ActionPlanError, "comment column appears more than once"
        ):
            parse_action_plan(
                "observation_id,action,comment,Comment\n1,comment,Intended,Other\n"
            )
        with self.assertRaisesRegex(ActionPlanError, "Line 2: .*has no name"):
            parse_action_plan("observation_id,action,comment,\n1,comment,Hi,stray\n")
        # Spreadsheets export empty trailing columns; those lose nothing.
        plan = parse_action_plan("observation_id,action,comment,,\n1,comment,Hi,,\n")
        self.assertEqual(plan.actions[0].comment, "Hi")
        self.assertEqual(plan.position_of(1), 1)
        self.assertIsNone(plan.action_for(2))

    def test_unclosed_quote_is_an_error_naming_the_row_it_starts_on(self):
        header = "observation_id,taxon_id,taxon_name,comment\n"
        rows = '5,10,Aus bus,ok\n6,10,Aus bus,"oops\n7,10,Aus bus,later\n'
        with self.assertRaisesRegex(ActionPlanError, "Line 3: this row can't be read"):
            parse_action_plan(header + rows)
        huge = header + '5,10,Aus bus,"' + "x" * 140_000
        with self.assertRaisesRegex(ActionPlanError, "Line 2"):
            parse_action_plan(huge)

    def test_line_numbers_follow_multi_line_comments(self):
        with self.assertRaisesRegex(ActionPlanError, "Line 5: action 'vote'"):
            parse_action_plan(
                "observation_id,action,comment\n"
                '5,comment,"one\n\ntwo"\n'
                "6,vote,x\n"
            )

    def test_superscript_digits_are_reported_not_raised(self):
        with self.assertRaisesRegex(ActionPlanError, "observation_id '5²'"):
            parse_action_plan("observation_id,taxon_id,taxon_name\n5²,4,X\n")
        with self.assertRaisesRegex(ActionPlanError, "taxon_id '4²'"):
            parse_action_plan("observation_id,taxon_id,taxon_name\n5,4²,X\n")


class ValidatePlanTaxaTests(unittest.TestCase):
    def plan(self, name="Lyophyllum elephantinum"):
        return parse_action_plan(
            f"observation_id,taxon_id,taxon_name\n1,4,{name}\n2,4,{name}\n"
        )

    def test_resolves_taxa_with_one_batched_fetch(self):
        calls = []

        def fetch(ids):
            calls.append(list(ids))
            return [
                {
                    "id": 4,
                    "name": "Lyophyllum elephantinum",
                    "rank": "species",
                    "ancestry": "47160/1/2",
                    "is_active": True,
                }
            ]

        plan = validate_plan_taxa(self.plan("lyophyllum  Elephantinum"), fetch)
        self.assertEqual(calls, [[4]])
        self.assertEqual(plan.taxa[4].ancestry, "47160/1/2")

    def test_rejects_missing_inactive_and_misnamed_taxa(self):
        with self.assertRaisesRegex(ActionPlanError, "not found"):
            validate_plan_taxa(self.plan(), lambda ids: [])
        with self.assertRaisesRegex(ActionPlanError, "inactive"):
            validate_plan_taxa(
                self.plan(),
                lambda ids: [
                    {"id": 4, "name": "Lyophyllum elephantinum", "is_active": False}
                ],
            )
        with self.assertRaisesRegex(
            ActionPlanError, "Line 2: taxon 4 is Lyophyllum decastes"
        ):
            validate_plan_taxa(
                self.plan(),
                lambda ids: [
                    {"id": 4, "name": "Lyophyllum decastes", "is_active": True}
                ],
            )


class EvaluatePlannedActionTests(unittest.TestCase):
    def setUp(self):
        patcher = patch(
            "observation_workbench.services.bulk_disagree.load_users_not_to_tag",
            return_value={"quiet_user"},
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_ready_identification_tags_only_conflicting_identifiers(self):
        obs = observation(
            ident("decastes_fan", DECASTES),
            ident("genus_helper", GENUS),
            ident("genus_disagreer", GENUS, disagreement=True),
            ident("quiet_user", DECASTES),
            ident("old_decastes", DECASTES, current=False),
            ident("agrees", ELEPHANTINUM),
        )
        result = evaluate_planned_action(IDENTIFY, obs, ME, ELEPHANTINUM)
        self.assertTrue(result.ready)
        self.assertEqual(result.tag_logins, ("decastes_fan", "genus_disagreer"))
        self.assertEqual(
            result.body,
            "Type sequence matches 'decastes-IN01'.\n\n@decastes_fan @genus_disagreer",
        )
        self.assertFalse(result.disagreement)
        self.assertEqual(result.warnings, ())

    def test_disagreement_only_when_target_is_an_ancestor_of_current_taxon(self):
        genus_row = PlannedAction(10, taxon_id=2, taxon_name="Lyophyllum")
        self.assertTrue(
            evaluate_planned_action(genus_row, observation(), ME, GENUS).disagreement
        )
        refine = evaluate_planned_action(
            IDENTIFY, observation(taxon=GENUS), ME, ELEPHANTINUM
        )
        self.assertFalse(refine.disagreement)

    def test_done_when_research_grade_at_target_or_already_mine(self):
        finished = evaluate_planned_action(
            IDENTIFY,
            observation(taxon=ELEPHANTINUM, grade="research"),
            ME,
            ELEPHANTINUM,
        )
        self.assertEqual(finished.state, "done")
        self.assertIn("Already Research Grade", finished.reason)
        mine = evaluate_planned_action(
            IDENTIFY, observation(ident(ME, ELEPHANTINUM)), ME, ELEPHANTINUM
        )
        self.assertEqual(mine.state, "done")
        self.assertIn("already Lyophyllum elephantinum", mine.reason)

    def test_warns_about_demotion_first_vote_and_replacing_my_id(self):
        result = evaluate_planned_action(
            IDENTIFY,
            observation(ident(ME, DECASTES), ident("x", DECASTES), grade="research"),
            ME,
            ELEPHANTINUM,
        )
        self.assertTrue(result.ready)
        joined = " ".join(result.warnings)
        self.assertIn("Research Grade as Lyophyllum decastes", joined)
        self.assertIn("Nobody else has identified this", joined)
        self.assertIn(
            "replaces your current identification, Lyophyllum decastes", joined
        )
        # My own conflicting ID is never tagged.
        self.assertEqual(result.tag_logins, ("x",))

    def test_comment_rows_skip_when_the_same_comment_is_already_mine(self):
        row = PlannedAction(
            10, action="comment", taxon_id=4, comment="Please  update.", tag_others=True
        )
        ready = evaluate_planned_action(
            row, observation(ident("decastes_fan", DECASTES)), ME, ELEPHANTINUM
        )
        self.assertTrue(ready.ready)
        self.assertEqual(ready.body, "Please  update.\n\n@decastes_fan")
        done = evaluate_planned_action(
            row,
            observation(
                comments=[StudyComment(1, ME, "Please update.\n\n@decastes_fan")]
            ),
            ME,
        )
        self.assertEqual(done.state, "done")
        hidden = evaluate_planned_action(
            row,
            observation(
                ident("decastes_fan", DECASTES),
                comments=[StudyComment(1, ME, "Please update.", hidden=True)],
            ),
            ME,
        )
        self.assertTrue(hidden.ready)

    def test_planned_comment_is_recognized_with_edits_but_not_inside_a_sentence(self):
        for body, planned, expected in (
            ("Please update.", "Please update.", True),
            ("Hi Bob, please update. Thanks!", "Please update.", True),
            ("Please update\n\n@fan", "Please update", True),
            ("@fan Please update @other", "Please update", True),
            ("\u00a0Please update.\u00a0", "Please update.", True),
            ("Do not\u00a0please update. again", "Please update.", False),
            ("First line.\r\nSecond line.", "First line.\nSecond line.", True),
            ("Do not send Please update. again.", "Please update.", False),
            ("I disagree with the genus.", "agree", False),
            ("Matches 'IN010'", "Matches 'IN01", False),
            ("Anything", "", False),
        ):
            with self.subTest(body=body, planned=planned):
                self.assertIs(contains_planned_comment(body, planned), expected)

    def test_long_run_of_spaces_in_a_comment_is_matched_quickly(self):
        body = "Please update.\n" + " " * 40_000 + "Thanks!"
        started = time.perf_counter()
        self.assertTrue(contains_planned_comment(body, "Please update."))
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_comment_rows_are_done_when_nothing_is_left_to_resolve(self):
        row = PlannedAction(
            10, action="comment", taxon_id=4, comment="Please update.", tag_others=True
        )
        agreed = observation(ident("a", ELEPHANTINUM), ident("quiet_user", DECASTES))
        result = evaluate_planned_action(row, agreed, ME, ELEPHANTINUM)
        self.assertEqual(result.state, "done")
        self.assertIn("Nobody left to tag", result.reason)
        finished = observation(
            ident("fan", DECASTES), taxon=ELEPHANTINUM, grade="research"
        )
        untagged = replace(row, tag_others=False)
        for planned in (row, untagged):
            result = evaluate_planned_action(planned, finished, ME, ELEPHANTINUM)
            self.assertEqual(result.state, "done")
            self.assertIn("Already Research Grade", result.reason)
        # A comment that asks for no tags is still worth posting until then.
        self.assertTrue(
            evaluate_planned_action(untagged, agreed, ME, ELEPHANTINUM).ready
        )

    def test_without_target_ancestry_tags_every_differing_identifier(self):
        result = evaluate_planned_action(
            IDENTIFY, observation(ident("genus_helper", GENUS)), ME, None
        )
        self.assertEqual(result.tag_logins, ("genus_helper",))


if __name__ == "__main__":
    unittest.main()
