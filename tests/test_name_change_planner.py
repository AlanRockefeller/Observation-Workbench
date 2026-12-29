import unittest

from observation_workbench.services.action_plan import ActionPlanError, normalize_name
from observation_workbench.services.name_change_planner import (
    KIND_HOLD,
    build_name_change_plans,
    parse_name_changes,
)

ME = "me"
GENUS = {"id": 2, "name": "Lyophyllum", "rank": "genus", "ancestry": "1"}
TARGET = {
    "id": 4,
    "name": "Lyophyllum elephantinum",
    "rank": "species",
    "ancestry": "1/2",
    "is_active": True,
}
DECASTES = {
    "id": 3,
    "name": "Lyophyllum decastes",
    "rank": "species",
    "ancestry": "1/2",
}
CLITOCYBE = {"id": 9, "name": "Clitocybe", "rank": "genus", "ancestry": "1"}

CHANGES = parse_name_changes(
    "taxon_id,taxon_name,field_values,comment,tag_others,hold\n"
    "4,Lyophyllum elephantinum,Lyophyllum 'decastes-IN01'|L. sp. 'IN01',"
    "Per Smith 2026.,yes,99:sequence is odd\n"
)


def ident(user, taxon, **extra):
    return {
        "id": hash(user) % 10000,
        "user": {"login": user},
        "taxon": taxon,
        "current": True,
        **extra,
    }


def record(obs_id, *idents, grade="needs_id", taxon=DECASTES, fields=(), **extra):
    return {
        "id": obs_id,
        "user": {"login": "observer"},
        "quality_grade": grade,
        "taxon": taxon,
        "identifications": list(idents),
        "ofvs": [{"name": n, "value": v} for n, v in fields],
        **extra,
    }


def fake_search(records, params):
    if "ident_taxon_id" in params:
        taxon_id = int(params["ident_taxon_id"])
        return [
            r
            for r in records
            if any(i["taxon"]["id"] == taxon_id for i in r["identifications"])
        ]
    ((field, value),) = params.items()
    name = field.removeprefix("field:")
    # iNaturalist's field search treats curly and straight quotes alike.
    return [
        r
        for r in records
        if any(
            o["name"] == name and normalize_name(o["value"]) == normalize_name(value)
            for o in r["ofvs"]
        )
    ]


def plans_for(records, login=ME):
    return build_name_change_plans(
        CHANGES,
        login=login,
        fetch_observations=lambda params: fake_search(records, params),
        fetch_taxa=lambda ids: [TARGET],
    )


class NameChangePlannerTests(unittest.TestCase):
    def test_parse_reads_aliases_holds_and_rejects_bad_rows(self):
        change = CHANGES[0]
        self.assertEqual(
            change.field_values, ("Lyophyllum 'decastes-IN01'", "L. sp. 'IN01'")
        )
        self.assertEqual(change.hold, {99: "sequence is odd"})
        with self.assertRaises(ActionPlanError) as ctx:
            parse_name_changes("taxon_id,taxon_name,hold\nx,Foo,\n4,Bar,abc\n")
        self.assertIn("Line 2", str(ctx.exception))
        self.assertIn("Line 3", str(ctx.exception))

    def test_sorts_observations_into_plans_and_holds(self):
        psn = ("Provisional Species Name", "Lyophyllum ’decastes-IN01’")
        other = ("Provisional Species Name", "Lyophyllum 'decastes-CA01'")
        its = ("DNA Barcode ITS", "ACGT")
        result = plans_for(
            [
                # Field names the taxon (curly quotes): planned with comment + tags.
                record(1, ident("fan", DECASTES), fields=[psn, its]),
                # Field names a different provisional: held.
                record(2, ident("x", TARGET), fields=[other, its]),
                # Sequence but no name field: held.
                record(3, ident("x", TARGET), fields=[its]),
                # Already RG at the target: skipped.
                record(
                    4,
                    ident("a", TARGET),
                    ident("b", TARGET),
                    grade="research",
                    taxon=TARGET,
                    fields=[psn],
                ),
                # Unsequenced, someone has the target: photo-judged plain ID.
                record(5, ident("x", TARGET)),
                # Listed in hold column.
                record(99, ident("x", TARGET), fields=[psn]),
                # My ID is already there but an old Clitocybe ID holds it back.
                record(6, ident(ME, TARGET), ident("old", CLITOCYBE), fields=[psn]),
                # Override names the target, PSN names another code: held.
                record(
                    11,
                    ident("x", TARGET),
                    fields=[
                        ("Provisional Species Name", "Lyophyllum 'decastes-CA01'"),
                        ("Species Name Override", "Lyophyllum elephantinum"),
                        its,
                    ],
                ),
                # Sequence-backed but RG as decastes: the demotes plan.
                record(
                    12,
                    ident("a", DECASTES),
                    ident("b", DECASTES),
                    grade="research",
                    fields=[psn, its],
                ),
                # Casual: skipped.
                record(7, ident("x", TARGET), grade="casual"),
                # Opted out of community taxon: held.
                record(
                    8,
                    ident("x", TARGET),
                    fields=[psn],
                    preferences={"prefers_community_taxon": False},
                ),
                # Unsequenced but RG as something else: a vote would demote it.
                record(
                    10,
                    ident("x", TARGET),
                    ident("a", GENUS),
                    ident("b", DECASTES),
                    ident("c", DECASTES),
                    grade="research",
                ),
            ]
        )
        seq = {a.observation_id: a for a in result.sequence_backed}
        self.assertEqual(set(seq), {1, 6})
        self.assertEqual(seq[1].action, "identify")
        self.assertEqual(seq[1].comment, "Per Smith 2026.")
        self.assertTrue(seq[1].tag_others)
        self.assertIn("DNA sequence present", seq[1].note)
        self.assertEqual(seq[6].action, "comment")
        self.assertIn("Per Smith 2026.", seq[6].comment)

        self.assertEqual([a.observation_id for a in result.unsequenced], [5])
        self.assertEqual(result.unsequenced[0].comment, "")
        self.assertFalse(result.unsequenced[0].tag_others)

        holds = {h.observation_id: h.reason for h in result.hold}
        self.assertEqual(set(holds), {2, 3, 8, 10, 11, 99})
        self.assertIn("Fields disagree", holds[11])
        self.assertEqual([a.observation_id for a in result.demotes], [12])
        self.assertIn("decastes-CA01", holds[2])
        self.assertIn("no name field", holds[3])
        self.assertEqual(holds[99], "sequence is odd")
        self.assertIn("would demote", holds[10])

        summary = result.summaries[0]
        self.assertEqual((summary.done, summary.casual), (1, 1))
        self.assertEqual((summary.sequence_backed, summary.comments), (1, 1))
        self.assertEqual((summary.unsequenced, summary.held), (1, 6))
        self.assertEqual(summary.demotes, 1)
        self.assertTrue(all(h.observation_id != 4 for h in result.hold))
        self.assertNotIn(KIND_HOLD, {a.action for a in result.sequence_backed})

    def test_photo_ids_no_holds_unsequenced_observations(self):
        changes = parse_name_changes(
            "taxon_id,taxon_name,photo_ids\n4,Lyophyllum elephantinum,no\n"
        )
        self.assertFalse(changes[0].photo_ids)
        result = build_name_change_plans(
            changes,
            login=ME,
            fetch_observations=lambda p: (
                [record(5, ident("x", TARGET))] if "ident_taxon_id" in p else []
            ),
            fetch_taxa=lambda ids: [TARGET],
        )
        self.assertEqual(result.unsequenced, [])
        self.assertIn("can't be identified from photos", result.hold[0].reason)

    def test_row_order_does_not_decide_between_two_changes(self):
        other = dict(TARGET, id=5, name="Lyophyllum novum")
        psn = "Provisional Species Name"
        # Identified as one new name, but its field names the other's code.
        records = [
            record(1, ident("x", TARGET), fields=[(psn, "L. sp. 'B'")]),
            # Listed in A's hold column although its field names B.
            record(2, fields=[(psn, "L. sp. 'B'")]),
            # Already finished as B; someone's old ID says A.
            record(
                3,
                ident("x", TARGET),
                grade="research",
                taxon=other,
                fields=[(psn, "L. sp. 'B'")],
            ),
            # Its one name is claimed by both changes: a person has to decide.
            record(4, fields=[(psn, "L. sp. 'shared'")]),
        ]
        rows = [
            "4,Lyophyllum elephantinum,L. sp. 'A'|L. sp. 'shared',2:leave alone\n",
            "5,Lyophyllum novum,L. sp. 'B'|L. sp. 'shared',\n",
        ]
        for ordered in (rows, rows[::-1]):
            result = build_name_change_plans(
                parse_name_changes(
                    "taxon_id,taxon_name,field_values,hold\n" + "".join(ordered)
                ),
                login=ME,
                fetch_observations=lambda p: fake_search(records, p),
                fetch_taxa=lambda ids: [TARGET, other],
            )
            self.assertEqual(
                [(a.observation_id, a.taxon_id) for a in result.sequence_backed],
                [(1, 5)],
            )
            holds = {h.observation_id: h.reason for h in result.hold}
            self.assertEqual(set(holds), {2, 4})
            self.assertEqual(holds[2], "leave alone")
            self.assertIn("more than one name change", holds[4])
            self.assertEqual(result.unsequenced, [])
            self.assertEqual(sum(s.held for s in result.summaries), 2)

    def test_evidence_that_fits_two_changes_is_held_in_either_order(self):
        other = dict(TARGET, id=5, name="Lyophyllum novum")
        shared = ("Provisional Species Name", "L. sp. 'shared'")
        only_b = ("Provisional Species Name", "L. sp. 'B'")
        records = [
            # Someone identified it as each new name; no sequence, no field.
            record(1, ident("x", TARGET), ident("y", other)),
            # Finished as A, but its field names both.
            record(
                2,
                ident("x", TARGET),
                ident("y", TARGET),
                grade="research",
                taxon=TARGET,
                fields=[shared],
            ),
            # Finished as A, but its field names only B: still a vote for B.
            record(
                3,
                ident("x", TARGET),
                ident("y", TARGET),
                grade="research",
                taxon=TARGET,
                fields=[only_b],
            ),
        ]
        rows = [
            "4,Lyophyllum elephantinum,L. sp. 'shared'\n",
            "5,Lyophyllum novum,L. sp. 'B'|L. sp. 'shared'\n",
        ]
        for ordered in (rows, rows[::-1]):
            result = build_name_change_plans(
                parse_name_changes(
                    "taxon_id,taxon_name,field_values\n" + "".join(ordered)
                ),
                login=ME,
                fetch_observations=lambda p: fake_search(records, p),
                fetch_taxa=lambda ids: [TARGET, other],
            )
            holds = {h.observation_id: h.reason for h in result.hold}
            self.assertEqual(set(holds), {1, 2})
            for reason in holds.values():
                self.assertIn("Lyophyllum elephantinum", reason)
                self.assertIn("Lyophyllum novum", reason)
            self.assertEqual(result.unsequenced, [])
            self.assertEqual(result.sequence_backed, [])
            self.assertEqual(
                [(a.observation_id, a.taxon_id) for a in result.demotes], [(3, 5)]
            )

    def test_tag_others_no_also_covers_followup_comments(self):
        changes = parse_name_changes(
            "taxon_id,taxon_name,tag_others\n4,Lyophyllum elephantinum,no\n"
        )
        named = [("Species Name Override", "Lyophyllum elephantinum")]
        records = [record(6, ident(ME, TARGET), ident("old", CLITOCYBE), fields=named)]
        result = build_name_change_plans(
            changes,
            login=ME,
            fetch_observations=lambda p: fake_search(records, p),
            fetch_taxa=lambda ids: [TARGET],
        )
        (row,) = result.sequence_backed
        self.assertEqual(row.action, "comment")
        self.assertFalse(row.tag_others)

    def test_account_wide_community_id_opt_out_is_held(self):
        psn = ("Provisional Species Name", "L. sp. 'IN01'")
        opted_out = {"login": "observer", "preferences": {"prefers_community_taxa": False}}
        result = plans_for(
            [
                record(1, fields=[psn], user=opted_out),
                # Opted back in for this observation only.
                record(
                    2,
                    fields=[psn],
                    user=opted_out,
                    preferences={"prefers_community_taxon": True},
                ),
                record(3, fields=[psn], preferences={"prefers_community_taxon": None}),
            ]
        )
        self.assertEqual([h.observation_id for h in result.hold], [1])
        self.assertIn("opted out", result.hold[0].reason)
        self.assertEqual([a.observation_id for a in result.sequence_backed], [2, 3])

    def test_malformed_csv_is_reported(self):
        header = "taxon_id,taxon_name,comment\n"
        with self.assertRaisesRegex(ActionPlanError, "Line 2: more cells"):
            parse_name_changes(header + "4,Bar baz,per Smith, 2026\n")
        with self.assertRaisesRegex(ActionPlanError, "Line 2: this row can't be read"):
            parse_name_changes(header + '4,Bar baz,"oops\n5,Foo bar,x\n')
        with self.assertRaisesRegex(ActionPlanError, "numeric taxon_id"):
            parse_name_changes(header + "4²,Bar baz,x\n")

    def test_bad_taxon_fails_before_scanning(self):
        calls = []
        with self.assertRaises(ActionPlanError):
            build_name_change_plans(
                CHANGES,
                login=ME,
                fetch_observations=lambda p: calls.append(p) or [],
                fetch_taxa=lambda ids: [dict(TARGET, name="Lyophyllum decastes")],
            )
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
