import importlib.util
import sys
import unittest
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / ".claude/skills/paper-to-plan/scripts/survey_field_values.py"
)
_spec = importlib.util.spec_from_file_location("survey_field_values", SCRIPT)
survey_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = survey_mod  # dataclasses look the module up here
_spec.loader.exec_module(survey_mod)


def record(obs_id, ident_taxon=None, **fields):
    names = {
        "psn": "Provisional Species Name",
        "override": "Species Name Override",
        "barcode": "Barcode Inferred Species or Name",
    }
    return {
        "id": obs_id,
        "ident_taxa": [ident_taxon] if ident_taxon else [],
        "ofvs": [{"name": names[k], "value": v} for k, v in fields.items()]
        + [{"name": "DNA Barcode ITS", "value": "ACGT"}],
    }


RECORDS = [
    record(1, 10, override="Rhizocybe vermicularis subsp. americanus"),
    record(
        2,
        10,
        psn="Rhizocybe vermicularis subsp. americanus",
        barcode="Rhizocybe vermicularis",
    ),
    record(3, override="Rhizocybe vermicularis subsp. americanus"),
    record(4, 99, psn="Rhizocybe sp. ‘X1’"),
    record(5, 10),
]


def fake_fetch(calls):
    def fetch(params):
        calls.append(dict(params))
        ((key, value),) = params.items()
        if key == "ident_taxon_id":
            return [r for r in RECORDS if int(value) in r["ident_taxa"]]
        name = key.removeprefix("field:")
        return [
            r
            for r in RECORDS
            if any(o["name"] == name and o["value"] == value for o in r["ofvs"])
        ]

    return fetch


class SurveyFieldValuesTests(unittest.TestCase):
    def test_tallies_values_and_marks_known_aliases(self):
        calls = []
        entry = survey_mod.SurveyEntry(
            "Rhizocybe americana",
            10,
            ("Rhizocybe vermicularis subsp. americanus", "Rhizocybe sp. 'X1'"),
        )
        result = survey_mod.survey(
            entry,
            fake_fetch(calls),
            find_taxon_ids=lambda name: [99] if "X1" in name else [],
        )
        self.assertEqual(result.observations, 5)
        values = {v.value: v for v in result.values}
        americanus = values["Rhizocybe vermicularis subsp. americanus"]
        self.assertEqual(americanus.count, 3)
        self.assertEqual(americanus.fields, {"Override", "PSN"})
        self.assertTrue(americanus.known)
        self.assertEqual(americanus.sample_id, 1)
        # Not an alias: shown, unmarked, so the user decides.
        self.assertFalse(values["Rhizocybe vermicularis"].known)
        # Curly quotes count as the straight-quoted alias.
        self.assertTrue(values["Rhizocybe sp. ‘X1’"].known)
        self.assertEqual(
            result.values[0].value, "Rhizocybe vermicularis subsp. americanus"
        )
        # Old-name taxon looked up and searched; DNA field never tallied.
        self.assertIn({"ident_taxon_id": "99"}, calls)
        self.assertNotIn("ACGT", values)
        # Each query sent once even if spellings coincide.
        keys = [tuple(sorted(c.items())) for c in calls]
        self.assertEqual(len(keys), len(set(keys)))

    def test_quote_variants(self):
        self.assertEqual(
            survey_mod.quote_variants("A sp. 'B1'"),
            ["A sp. 'B1'", "A sp. ‘B1’"],
        )
        self.assertEqual(survey_mod.quote_variants("Plain name"), ["Plain name"])

    def test_format_marks_known_values(self):
        entry = survey_mod.SurveyEntry("New name", 10, ("Old name",))
        result = survey_mod.SurveyResult(
            entry,
            2,
            [
                survey_mod.FieldValue("Old name", 2, {"PSN"}, 7, True),
                survey_mod.FieldValue("Other", 1, {"Barcode"}, 8, False),
            ],
        )
        text = survey_mod.format_result(result)
        self.assertIn("= ", text.splitlines()[1])
        self.assertTrue(text.splitlines()[2].startswith("    "))


if __name__ == "__main__":
    unittest.main()
