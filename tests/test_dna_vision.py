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
    name_key,
    same_fungus,
    same_name,
    with_ranks,
    without_rank,
)

MUSCARIA = Target(1001, "Amanita muscaria", "species", (47170, 1000))
VALIDATED = Remark("stevilkinevil", "2026-02-01T00:00:00+00:00", "Amanita muscaria")
GOOD = vision(("Amanita muscaria", 0.8), ("Amanita pantherina", 0.1))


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

    def test_each_site_spells_varieties_its_own_way(self):
        for name in ("Amanita muscaria var. guessowii", "Amanita muscaria f. guessowii",
                     "Amanita muscaria subsp. guessowii", "Amanita muscaria guessowii"):
            self.assertEqual(without_rank(name), "Amanita muscaria guessowii")
        for name in ("Amanita muscaria", "Amanita sp. 'IN57'", "Amanita"):
            self.assertEqual(without_rank(name), name)
            self.assertEqual(with_ranks(name), [name])
        self.assertIn("Amanita muscaria var. guessowii", with_ranks("Amanita muscaria guessowii"))
        self.assertEqual(with_ranks("Amanita muscaria f. alba"), ["Amanita muscaria f. alba"])
        self.assertEqual(with_ranks("Agaricus caribaeus group"), ["Agaricus caribaeus group"])
        self.assertNotEqual(name_key("Agaricus caribaeus group"), name_key("Agaricus caribaeus"))


class ScoreTests(unittest.TestCase):
    def test_agreement_is_automatic(self):
        result = score()
        self.assertEqual(result.score, 92)
        self.assertTrue(result.automatic)

    def test_vision_needs_ten_percent_on_the_barcodes_name(self):
        results = [score(seen=vision(("Amanita muscaria", c))) for c in (1.0, 0.6, 0.3, 0.1, 0.0999, 0.05)]
        self.assertEqual([r.score for r in results], [100, 84, 72, 64, 64, 62])
        self.assertEqual([r.automatic for r in results], [True, True, True, True, False, False])
        self.assertIn("below 10%", results[-1].review_reasons[0])

    def test_identity_below_998_lowers_the_score_but_can_pass(self):
        result = score(barcode=dna(identity=99.7))
        self.assertEqual(result.score, 92 - 8)
        self.assertTrue(result.automatic)

    def test_identity_below_995_always_needs_a_person(self):
        result = score(barcode=dna(identity=99.4), seen=vision(("Amanita muscaria", 1.0)))
        self.assertLessEqual(result.score, 70)
        self.assertFalse(result.automatic)

    def test_the_name_need_not_be_visions_first_choice(self):
        def listed(chance):
            return score(seen=vision(("Amanita pantherina", 0.5), ("Russula emetica", 0.3), ("Amanita muscaria", chance)))

        self.assertTrue(listed(0.1).automatic)
        self.assertEqual(listed(0.1).score, 48)
        self.assertFalse(listed(0.09).automatic)
        self.assertIn("its first choice is Amanita pantherina", listed(0.09).review_reasons[0])

    def test_the_barcodes_best_name_decides(self):
        # Another name matched too, and is Vision's first choice.
        close = dna(votes=167, total=172, others=[{"name": "Amanita pantherina", "votes": 1, "identity": 99.9}])
        first = ("Amanita pantherina", 0.8)
        self.assertFalse(score(barcode=close, seen=vision(first, ("Amanita muscaria", 0.05))).automatic)
        result = score(barcode=close, seen=vision(first, ("Amanita muscaria", 0.15)))
        self.assertTrue(result.automatic)
        self.assertEqual(result.dna_name, "Amanita muscaria")

    def test_vision_must_list_the_name(self):
        second = score(seen=vision(("Amanita pantherina", 0.5), ("Amanita muscaria", 0.4)))
        genus = score(seen=vision(("Amanita pantherina", 0.9)))
        other = score(seen=vision(("Russula emetica", 0.9)))
        self.assertGreater(second.score, genus.score)
        self.assertGreater(genus.score, other.score)
        for result in (genus, other):
            self.assertFalse(result.automatic)
            self.assertIn("doesn't list Amanita muscaria", result.review_reasons[0])

    def test_not_a_fungus(self):
        self.assertFalse(score(seen=vision(("Amanita muscaria", 0.9), verdict="unsure")).automatic)

    def test_a_variety_agrees_with_its_species(self):
        result = score(barcode=dna("Amanita muscaria subsp. flavivolvata"))
        self.assertTrue(result.agrees)

    def test_a_variety_written_without_its_rank(self):
        target = Target(1004, "Amanita muscaria guessowii", "variety", (47170, 1000, 1001))
        for barcode, seen in (
            ("Amanita muscaria var. guessowii", "Amanita muscaria guessowii"),
            ("Amanita muscaria guessowii", "Amanita muscaria var. guessowii"),
            ("Amanita muscaria guessowii", "Amanita muscaria"),
        ):
            result = score(barcode=dna(barcode), seen=vision((seen, 0.8)), target=target)
            self.assertTrue(result.automatic, result.review_reasons)
        group = score(barcode=dna("Amanita muscaria group"), seen=vision(("Amanita muscaria", 0.8)))
        self.assertFalse(group.automatic)

    def test_split_weak_and_doubtful_barcodes(self):
        self.assertEqual(score(barcode=dna(votes=7, total=10)).score, 92 - 12)
        self.assertEqual(score(barcode=dna(votes=1, total=1)).score, 92 - 8)
        self.assertFalse(score(barcode=dna(its=False)).automatic)
        self.assertFalse(score(barcode=dna(conflicts=["Russula emetica"])).automatic)
        mixed = {"status": "mixed", "total": 4, "length": 600, "its": True, "others": [
            {"name": "Amanita muscaria", "votes": 2, "identity": 99.9},
            {"name": "Amanita pantherina", "votes": 2, "identity": 99.9},
        ]}
        self.assertFalse(score(barcode=mixed).automatic)
        self.assertFalse(score(barcode={"status": "none", "others": []}).automatic)

    def test_a_name_missing_from_the_site_needs_a_person(self):
        result = score(target=None, target_problem="Amanita muscaria isn't an active iNaturalist name")
        self.assertIn("isn't an active", result.review_reasons[0])

    def test_your_earlier_id_needs_you(self):
        mine = Remark("me", name="Amanita pantherina", taxon_id=1002, is_mine=True)
        self.assertFalse(score(subject(mine)).automatic)

    def test_a_coarser_name_would_be_a_disagreement(self):
        self.assertFalse(score(target=Target(1001, "Amanita muscaria", disagreement=True)).automatic)


class LinkedTests(unittest.TestCase):
    MO = Target(20, "Amanita muscaria")

    def linked(self, *remarks, seen=GOOD, photos=(Photo(1, ()),), **extra):
        there = Subject("mo", 55, "https://mushroomobserver.org/55", remarks=tuple(remarks), photos=photos, **extra)
        return score(subject(VALIDATED, observed_on="2026-10-01"), linked=there, linked_target=self.MO, linked_vision=seen)

    def test_a_linked_record_that_agrees_changes_nothing(self):
        self.assertEqual(self.linked(observed_on="2026-10-02").score, 92)
        self.assertTrue(self.linked().automatic)

    def test_the_less_certain_photos_count(self):
        self.assertEqual(self.linked(seen=vision(("Amanita muscaria", 0.3))).score, 72)
        self.assertEqual(self.linked(seen=vision(("Amanita muscaria", 1.0))).score, 92)

    def test_another_fungus_or_no_photos_there(self):
        self.assertFalse(self.linked(seen=vision(("Russula emetica", 0.9))).automatic)
        self.assertFalse(self.linked(seen={}, photos=()).automatic)

    def test_the_linked_photos_need_ten_percent_too(self):
        for chance, enough in ((0.1, True), (0.09, False)):
            result = self.linked(seen=vision(("Amanita pantherina", 0.6), ("Amanita muscaria", chance)))
            self.assertEqual(result.automatic, enough)

    def test_doubts_raised_there(self):
        trouble = self.linked(Remark("ann", "", "This sequence is contaminated"))
        self.assertEqual((trouble.score, trouble.linked_flagged), (92 - 45, frozenset({0})))
        # Counted from this record's autovalidation, as the other has none.
        renamed = self.linked(Remark("ann", "2026-03-01T00:00:00.000Z", name="Russula emetica"))
        self.assertEqual((renamed.score, renamed.automatic), (92 - 35, False))
        self.assertFalse(self.linked(field_names=("Russula emetica",)).automatic)
        mine = self.linked(Remark("me", name="Amanita pantherina", is_mine=True))
        self.assertFalse(mine.automatic)
        self.assertFalse(self.linked(observed_on="2025-06-01").automatic)

    def test_same_fungus(self):
        other = vision(("Russula emetica", 0.9))
        self.assertTrue(same_fungus("Amanita muscaria", GOOD, GOOD))
        self.assertTrue(same_fungus("Amanita muscaria", other, other))  # the barcode is the odd one
        self.assertFalse(same_fungus("Amanita muscaria", GOOD, other))
        self.assertFalse(same_fungus("Amanita muscaria", GOOD, {}))
        for chance, same in ((0.1, True), (0.09, False)):
            there = vision(("Russula emetica", 0.6), ("Amanita muscaria", chance))
            self.assertEqual(same_fungus("Amanita muscaria", GOOD, there), same)


class DiscussionTests(unittest.TestCase):
    def test_a_warning_typed_by_the_validator_counts(self):
        warned = score(subject(VALIDATED, Remark("stevilkinevil", "", "This sequence is contaminated")))
        self.assertFalse(warned.automatic)
        self.assertTrue(score(subject(VALIDATED)).automatic)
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
            self.assertFalse(result.automatic)
            self.assertEqual(result.flagged, frozenset({0}))
        for text in ("its cap is bad", "Thanks for the sequence, no problem", "ITS matches perfectly"):
            self.assertFalse(mentions_sequence_trouble(text), text)

    def test_other_names_count_only_after_the_autovalidation(self):
        def with_id(when):
            return score(subject(VALIDATED, Remark("ann", when, name="Russula emetica", taxon_id=2001, ancestry=(47170, 2000))))

        self.assertEqual(with_id("2026-01-01T00:00:00+00:00").score, 92)
        later = with_id("2026-03-01T00:00:00+00:00")
        self.assertEqual((later.score, later.automatic), (92 - 35, False))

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
        self.assertFalse(score(subject(contested=True)).automatic)
        renamed = score(subject(field_names=("Russula emetica",)))
        self.assertEqual((renamed.score, renamed.automatic), (92 - 25, False))
        self.assertEqual(score(subject(field_names=("Amanita muscaria",))).score, 92)

    def test_autovalidation_comments(self):
        self.assertTrue(is_autovalidation(VALIDATED))
        self.assertFalse(is_autovalidation(Remark("stevilkinevil", body="Amanita muscaria looks odd")))
        self.assertFalse(is_autovalidation(Remark("ann", body="Amanita muscaria")))


if __name__ == "__main__":
    unittest.main()
