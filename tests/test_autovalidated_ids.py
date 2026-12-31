"""How the autovalidated IDs tool finds the taxon that a name stands for."""

import unittest
from types import SimpleNamespace
from unittest import mock

from dna_vision_fakes import (
    GUESSOWII,
    MUSCARIA,
    TUBARIA,
    TUBARIA_COMPLEX,
    FakeINat,
    comment,
    its,
    observation,
)

from observation_workbench.api.parsers import parse_observation
from observation_workbench.services.autovalidated_ids import (
    AUTOVALIDATOR_LOGIN,
    AutovalidatedPlanStats,
    TaxonNameResolver,
    _candidate_from_refreshed,
    _shortlist_page,
    without_variety_rank,
)


def validated(obs_id, name, tax):
    raw = observation(obs_id, its(obs_id), tax, quality_grade="research", community_taxon=tax)
    raw["ofvs"].append({"name": "Provisional Species Name", "value": name})
    raw["comments"].append(comment(AUTOVALIDATOR_LOGIN, name))
    return parse_observation(raw)


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeINat()
        self.resolver = TaxonNameResolver(self.client)

    def test_varieties_are_looked_up_without_their_rank(self):
        for rank in ("var. ", "f. ", "subsp. ", "ssp. ", ""):
            taxon = TaxonNameResolver(self.client).resolve(f"Amanita muscaria {rank}guessowii")
            self.assertEqual(taxon.taxon_id, GUESSOWII["id"], rank)

    def test_other_names_are_left_alone(self):
        for name in ("Amanita muscaria", "Amanita sp. 'IN57'", "Amanita"):
            self.assertEqual(without_variety_rank(name), name)
        self.assertEqual(self.resolver.resolve("Amanita muscaria").taxon_id, MUSCARIA["id"])
        self.assertIsNone(self.resolver.resolve("Amanita unheard"))

    def test_the_species_wins_over_the_complex_in_any_order(self):
        for results in ([TUBARIA_COMPLEX, TUBARIA], [TUBARIA, TUBARIA_COMPLEX]):
            with mock.patch.object(self.client, "get_taxa_autocomplete", return_value={"results": results}):
                taxon = TaxonNameResolver(self.client).resolve("Tubaria furfuracea")
            self.assertEqual((taxon.taxon_id, taxon.rank), (TUBARIA["id"], "species"))

    def test_a_complex_alone_is_still_found(self):
        with mock.patch.object(self.client, "get_taxa_autocomplete", return_value={"results": [TUBARIA_COMPLEX]}):
            self.assertEqual(self.resolver.resolve("Tubaria furfuracea").taxon_id, TUBARIA_COMPLEX["id"])


class PlanTests(unittest.TestCase):
    def candidate(self, obs, stats):
        loader = SimpleNamespace(_db=SimpleNamespace(is_bulk_disagree_skipped=lambda _id: False))
        kept = _shortlist_page([obs], loader, stats, skip_matching_consensus=True)
        if not kept:
            return None
        taxon = TaxonNameResolver(FakeINat()).resolve(kept[0][1])
        return _candidate_from_refreshed(
            obs, taxon, login="me", report_unresolved_names=True, stats=stats, skip_matching_consensus=True
        )

    def test_a_community_id_of_the_complex_can_be_refined_to_the_species(self):
        found = self.candidate(validated(1, "Tubaria furfuracea", TUBARIA_COMPLEX), AutovalidatedPlanStats())
        self.assertEqual((found.target_taxon_id, found.target_taxon_rank), (TUBARIA["id"], "species"))
        self.assertFalse(found.explicit_disagreement)

    def test_a_community_id_of_the_species_needs_nothing(self):
        stats = AutovalidatedPlanStats()
        self.assertIsNone(self.candidate(validated(1, "Tubaria furfuracea", TUBARIA), stats))
        self.assertEqual(stats.skipped_consensus_already_matches, 1)

    def test_a_variety_keeps_its_plan_after_the_second_read(self):
        found = self.candidate(validated(1, "Amanita muscaria var. guessowii", MUSCARIA), AutovalidatedPlanStats())
        self.assertEqual(found.target_taxon_id, GUESSOWII["id"])


if __name__ == "__main__":
    unittest.main()
