"""How DNA + Vision ID scores an observation."""

import time
import unittest

from dna_vision_fakes import dna, vision

from observation_workbench.services.dna_vision import (
    Assessment,
    Photo,
    Remark,
    Subject,
    Target,
    assess,
    clean_name,
    is_autovalidation,
    mentions_sequence_trouble,
    same_fungus,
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
        self.assertEqual(result.score, 92)
        self.assertTrue(result.automatic(CUTOFF))
        self.assertFalse(result.automatic(93))

    def test_a_hesitant_vision_goes_to_review(self):
        scores = [score(seen=vision(("Amanita muscaria", c))).score for c in (1.0, 0.7, 0.6, 0.3, 0.05)]
        self.assertEqual(scores, [100, 88, 84, 72, 62])
        self.assertEqual([s >= CUTOFF for s in scores], [True, True, False, False, False])

    def test_identity_below_998_lowers_the_score_but_can_pass(self):
        result = score(barcode=dna(identity=99.7))
        self.assertEqual(result.score, 92 - 8)
        self.assertTrue(result.automatic(80))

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
        self.assertEqual(score(barcode=dna(votes=7, total=10)).score, 92 - 12)
        self.assertEqual(score(barcode=dna(votes=1, total=1)).score, 92 - 8)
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


class LinkedTests(unittest.TestCase):
    MO = Target(20, "Amanita muscaria")

    def linked(self, *remarks, seen=GOOD, photos=(Photo(1, ()),), **extra):
        there = Subject("mo", 55, "https://mushroomobserver.org/55", remarks=tuple(remarks), photos=photos, **extra)
        return score(subject(VALIDATED, observed_on="2026-10-01"), linked=there, linked_target=self.MO, linked_vision=seen)

    def test_a_linked_record_that_agrees_changes_nothing(self):
        self.assertEqual(self.linked(observed_on="2026-10-02").score, 92)
        self.assertTrue(self.linked().automatic(CUTOFF))

    def test_the_less_certain_photos_count(self):
        self.assertEqual(self.linked(seen=vision(("Amanita muscaria", 0.3))).score, 72)
        self.assertEqual(self.linked(seen=vision(("Amanita muscaria", 1.0))).score, 92)

    def test_another_fungus_or_no_photos_there(self):
        self.assertFalse(self.linked(seen=vision(("Russula emetica", 0.9))).automatic(1))
        self.assertFalse(self.linked(seen={}, photos=()).automatic(1))

    def test_doubts_raised_there(self):
        trouble = self.linked(Remark("ann", "", "This sequence is contaminated"))
        self.assertEqual((trouble.score, trouble.linked_flagged), (92 - 45, frozenset({0})))
        # Counted from this record's autovalidation, as the other has none.
        renamed = self.linked(Remark("ann", "2026-03-01T00:00:00.000Z", name="Russula emetica"))
        self.assertEqual(renamed.score, 92 - 35)
        mine = self.linked(Remark("me", name="Amanita pantherina", is_mine=True))
        self.assertFalse(mine.automatic(1))
        self.assertFalse(self.linked(observed_on="2025-06-01").automatic(1))

    def test_same_fungus(self):
        other = vision(("Russula emetica", 0.9))
        self.assertTrue(same_fungus("Amanita muscaria", GOOD, GOOD))
        self.assertTrue(same_fungus("Amanita muscaria", other, other))  # the barcode is the odd one
        self.assertFalse(same_fungus("Amanita muscaria", GOOD, other))
        self.assertFalse(same_fungus("Amanita muscaria", GOOD, {}))


class DiscussionTests(unittest.TestCase):
    def test_a_warning_typed_by_the_validator_counts(self):
        warned = score(subject(VALIDATED, Remark("stevilkinevil", "", "This sequence is contaminated")))
        self.assertFalse(warned.automatic(CUTOFF))
        self.assertTrue(score(subject(VALIDATED)).automatic(CUTOFF))
        for body in ("Sequence contaminated", "Barcode mismatch"):
            self.assertFalse(is_autovalidation(Remark("stevilkinevil", "", body)), body)

    def test_a_run_of_apostrophes_is_read_quickly(self):
        began = time.monotonic()
        for mark in ("'", "’", "' ", "a'"):
            self.assertFalse(mentions_sequence_trouble("sequence " + mark * 5000 + " thanks"))
            self.assertFalse(mentions_sequence_trouble("wrong " + mark * 5000 + " thanks"))
        self.assertLess(time.monotonic() - began, 1)
        for text in ("The 'sequence' is wrong", "This 'ITS' looks 'wrong'", "wrong 'barcode' here"):
            self.assertTrue(mentions_sequence_trouble(text), text)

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

        self.assertEqual(with_id("2026-01-01T00:00:00+00:00").score, 92)
        self.assertEqual(with_id("2026-03-01T00:00:00+00:00").score, 92 - 35)

    def test_names_in_later_comments(self):
        def said(text):
            return score(subject(VALIDATED, Remark("ann", "2026-03-01T00:00:00+00:00", text))).score

        self.assertEqual(said("Looks more like Amanita pantherina to me"), 92 - 35)
        self.assertEqual(said("Nice Amanita muscaria! This looks great."), 92)

    def test_a_coarser_later_id_is_no_objection(self):
        genus = Remark("ann", "2026-03-01T00:00:00+00:00", name="Amanita", taxon_id=1000, ancestry=(47170,))
        self.assertEqual(score(subject(VALIDATED, genus)).score, 92)

    def test_mushroom_observer_counts_from_the_sequence_date(self):
        later = Remark("ann", "2026-03-01T00:00:00.000Z", name="Russula emetica", taxon_id=2001)
        self.assertEqual(score(subject(later, sequenced_at="2026-02-01T00:00:00.000Z")).score, 92 - 35)

    def test_contested_and_renamed(self):
        self.assertFalse(score(subject(contested=True)).automatic(1))
        self.assertEqual(score(subject(field_names=("Russula emetica",))).score, 92 - 25)
        self.assertEqual(score(subject(field_names=("Amanita muscaria",))).score, 92)

    def test_autovalidation_comments(self):
        self.assertTrue(is_autovalidation(VALIDATED))
        self.assertFalse(is_autovalidation(Remark("stevilkinevil", body="Amanita muscaria looks odd")))
        self.assertFalse(is_autovalidation(Remark("ann", body="Amanita muscaria")))


if __name__ == "__main__":
    unittest.main()
