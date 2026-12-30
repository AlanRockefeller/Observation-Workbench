"""How DNA + Vision ID scores an observation."""

import unittest

from dna_vision_fakes import dna, vision

from observation_workbench.services.dna_vision import (
    Assessment,
    Remark,
    Subject,
    Target,
    assess,
    clean_name,
    is_autovalidation,
    mentions_sequence_trouble,
    same_name,
)

MUSCARIA = Target(1001, "Amanita muscaria", "species", (47170, 1000))
VALIDATED = Remark("stevilkinevil", "2026-02-01T00:00:00+00:00", "Amanita muscaria")
GOOD = vision(("Amanita muscaria", 0.8), ("Amanita pantherina", 0.1))
CUTOFF = 85


def subject(*remarks, **extra):
    return Subject("inat", 1, "https://example/1", remarks=tuple(remarks), current_name="Amanita", **extra)


def known(name):
    return name in {"Amanita muscaria", "Amanita pantherina", "Russula emetica"}


def score(sub=None, barcode=None, seen=GOOD, target=MUSCARIA, **extra) -> Assessment:
    return assess(sub or subject(), barcode or dna(), seen, target, is_known_name=known, **extra)


class NameTests(unittest.TestCase):
    def test_one_name_however_it_is_written(self):
        for a, b in (
            ('Amanita "sp-IN57"', "Amanita sp. 'IN57'"),
            ("Amanita sp-IN57", "Amanita sp. 'IN57'"),
            ("Amanita muscaria-ca02", "Amanita muscaria"),
            ("Amanita muscaria (L.) Lam.", "amanita muscaria"),
            ("Amanita muscaria subsp. flavivolvata", "Amanita muscaria flavivolvata"),
        ):
            self.assertTrue(same_name(a, b), (a, b))
        self.assertFalse(same_name("Amanita sp. 'IN57'", "Amanita sp. 'IN58'"))
        self.assertEqual(clean_name('Lactifluus "subvellereus-IN02"'), "Lactifluus sp. 'subvellereus-IN02'")


class ScoreTests(unittest.TestCase):
    def test_agreement_is_automatic(self):
        result = score()
        self.assertEqual(result.score, 97)
        self.assertTrue(result.automatic(CUTOFF))
        self.assertFalse(result.automatic(98))

    def test_identity_below_998_lowers_the_score_but_can_pass(self):
        result = score(barcode=dna(identity=99.7))
        self.assertLess(result.score, score().score)
        self.assertTrue(result.automatic(CUTOFF))

    def test_identity_below_995_always_needs_a_person(self):
        result = score(barcode=dna(identity=99.4), seen=vision(("Amanita muscaria", 1.0)))
        self.assertLessEqual(result.score, 70)
        self.assertFalse(result.automatic(1))

    def test_vision_must_have_the_name_first(self):
        second = score(seen=vision(("Amanita pantherina", 0.5), ("Amanita muscaria", 0.4)))
        genus = score(seen=vision(("Amanita pantherina", 0.9)))
        other = score(seen=vision(("Russula emetica", 0.9)))
        self.assertGreater(second.score, genus.score)
        self.assertGreater(genus.score, other.score)
        for result in (second, genus, other):
            self.assertFalse(result.automatic(1))

    def test_not_a_fungus(self):
        self.assertFalse(score(seen=vision(("Amanita muscaria", 0.9), verdict="unsure")).automatic(1))

    def test_a_variety_agrees_with_its_species(self):
        result = score(barcode=dna("Amanita muscaria subsp. flavivolvata"))
        self.assertTrue(result.agrees)

    def test_split_weak_and_doubtful_barcodes(self):
        self.assertEqual(score(barcode=dna(votes=7, total=10)).score, 97 - 12)
        self.assertEqual(score(barcode=dna(votes=1, total=1)).score, 97 - 8)
        self.assertFalse(score(barcode=dna(its=False)).automatic(1))
        self.assertFalse(score(barcode=dna(conflicts=["Russula emetica"])).automatic(1))
        mixed = {"status": "mixed", "total": 4, "length": 600, "its": True, "others": [
            {"name": "Amanita muscaria", "votes": 2, "identity": 99.9},
            {"name": "Amanita pantherina", "votes": 2, "identity": 99.9},
        ]}
        self.assertFalse(score(barcode=mixed).automatic(1))
        self.assertFalse(score(barcode={"status": "none", "others": []}).automatic(1))

    def test_a_name_missing_from_the_site_needs_a_person(self):
        result = score(target=None, target_problem="Amanita muscaria isn't an active iNaturalist name")
        self.assertIn("isn't an active", result.review_reasons[0])

    def test_your_earlier_id_needs_you(self):
        mine = Remark("me", name="Amanita pantherina", taxon_id=1002, is_mine=True)
        self.assertFalse(score(subject(mine)).automatic(1))

    def test_a_coarser_name_would_be_a_disagreement(self):
        self.assertFalse(score(target=Target(1001, "Amanita muscaria", disagreement=True)).automatic(1))


class DiscussionTests(unittest.TestCase):
    def test_sequence_trouble(self):
        for text in (
            "Could be a mismatched sequence",
            "The DNA doesn't match the photos",
            "I think this sample was contaminated.",
            "Wrong tube?",
            "There is a problem with the sequence",
            "La secuencia no corresponde",
        ):
            self.assertTrue(mentions_sequence_trouble(text), text)
            result = score(subject(Remark("ann", "2020-01-01T00:00:00+00:00", text)))
            self.assertLess(result.score, 60)
            self.assertFalse(result.automatic(1))
            self.assertEqual(result.flagged, frozenset({0}))
        for text in ("its cap is bad", "Thanks for the sequence, no problem", "ITS matches perfectly"):
            self.assertFalse(mentions_sequence_trouble(text), text)

    def test_other_names_count_only_after_the_autovalidation(self):
        def with_id(when):
            return score(subject(VALIDATED, Remark("ann", when, name="Russula emetica", taxon_id=2001, ancestry=(47170, 2000))))

        self.assertEqual(with_id("2026-01-01T00:00:00+00:00").score, 97)
        self.assertEqual(with_id("2026-03-01T00:00:00+00:00").score, 97 - 35)

    def test_names_in_later_comments(self):
        def said(text):
            return score(subject(VALIDATED, Remark("ann", "2026-03-01T00:00:00+00:00", text))).score

        self.assertEqual(said("Looks more like Amanita pantherina to me"), 97 - 35)
        self.assertEqual(said("Nice Amanita muscaria! This looks great."), 97)

    def test_a_coarser_later_id_is_no_objection(self):
        genus = Remark("ann", "2026-03-01T00:00:00+00:00", name="Amanita", taxon_id=1000, ancestry=(47170,))
        self.assertEqual(score(subject(VALIDATED, genus)).score, 97)

    def test_mushroom_observer_counts_from_the_sequence_date(self):
        later = Remark("ann", "2026-03-01T00:00:00.000Z", name="Russula emetica", taxon_id=2001)
        self.assertEqual(score(subject(later, sequenced_at="2026-02-01T00:00:00.000Z")).score, 97 - 35)

    def test_contested_and_renamed(self):
        self.assertFalse(score(subject(contested=True)).automatic(1))
        self.assertEqual(score(subject(field_names=("Russula emetica",))).score, 97 - 25)
        self.assertEqual(score(subject(field_names=("Amanita muscaria",))).score, 97)

    def test_autovalidation_comments(self):
        self.assertTrue(is_autovalidation(VALIDATED))
        self.assertFalse(is_autovalidation(Remark("stevilkinevil", body="Amanita muscaria looks odd")))
        self.assertFalse(is_autovalidation(Remark("ann", body="Amanita muscaria")))


if __name__ == "__main__":
    unittest.main()
