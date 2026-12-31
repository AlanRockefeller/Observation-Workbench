"""Finding, preparing and remembering observations for DNA + Vision ID."""

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from dna_vision_fakes import (
    GUESSOWII,
    LOGIN,
    MUSCARIA,
    PANTHERINA,
    TUBARIA,
    TUBARIA_COMPLEX,
    FakeGenBank,
    FakeINat,
    FakeMO,
    FakeVision,
    comment,
    dna,
    ident,
    its,
    link_to_inat,
    link_to_mo,
    lsu,
    mo_name,
    mo_observation,
    observation,
    vision,
)

from observation_workbench.api.mycomap_vision import MycomapVisionError
from observation_workbench.models import StudyTaxon
from observation_workbench.services import dna_vision_store as status
from observation_workbench.services.dna_vision_engine import (
    DNAVisionEngine,
    EngineBlocked,
    EngineEvents,
    INatSite,
    MONamer,
    MOSite,
    MOWriteUncertain,
)
from observation_workbench.services.dna_vision_store import DNAVisionStore

GOOD = vision(("Amanita muscaria", 0.8))


def running():
    return False


class EngineCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = DNAVisionStore(Path(tmp.name) / "dna_vision.db")
        self.addCleanup(self.store.close)
        self.passed = []
        self.lookups = []

    def engine(self, site, seen, answer=None, other=None):
        def lookup(bases, exclude):
            self.lookups.append((bases, tuple(exclude)))
            return dict(answer(bases) if callable(answer) else answer or dna())

        return DNAVisionEngine(
            site, self.store, lambda: "token", other=other, vision=seen, lookup=lookup,
            events=EngineEvents(passed_over=lambda *args: self.passed.append(args)),
        )

    def drain(self, engine):
        found = []
        while (prepared := engine.next(running)) is not None:
            found.append(prepared)
        return found


class INatEngineTests(EngineCase):
    def site(self, *observations):
        self.inat = FakeINat(*observations)
        return INatSite(self.inat, LOGIN, lambda: "jwt")

    def test_newest_first_and_never_vision_twice(self):
        site = self.site(*(observation(i, its(i)) for i in (1, 2, 3)))
        seen = FakeVision({i: GOOD for i in (1, 2, 3)})
        found = self.drain(self.engine(site, seen))
        self.assertEqual([p.obs_id for p in found], [3, 2, 1])
        self.assertEqual(found[0].target.taxon_id, MUSCARIA["id"])
        self.assertTrue(found[0].assessment.automatic)
        # Nothing was marked reviewed, so another run finds them, without asking Vision.
        self.assertEqual(len(self.drain(self.engine(site, seen))), 3)
        self.assertEqual(seen.asked, [3, 2, 1])

    def test_the_reviewed_list_is_permanent_and_per_account(self):
        site = self.site(observation(1, its(1)), observation(2, its(2)))
        self.store.save("inat", "ME", 2, status=status.SKIPPED)
        self.store.save("mo", LOGIN, 1, status=status.SKIPPED)  # the other site's list
        engine = self.engine(site, FakeVision({1: GOOD}))
        self.assertEqual([p.obs_id for p in self.drain(engine)], [1])
        self.assertEqual(self.store.known_ids("inat", "someone else", [1, 2]), set())

    def test_several_workers_share_the_walk(self):
        ids = range(1, 41)
        engine = self.engine(self.site(*(observation(i, its(i)) for i in ids)), FakeVision({i: GOOD for i in ids}))
        found, lock = [], threading.Lock()

        def work():
            while (prepared := engine.next(running)) is not None:
                with lock:
                    found.append(prepared.obs_id)

        workers = [threading.Thread(target=work) for _ in range(4)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(30)
        self.assertEqual(sorted(found), list(ids))
        self.assertIsNone(engine.next(running))
        self.inat.observations[99] = observation(99, its(99))
        engine.vision.answers[99] = GOOD
        self.assertIsNone(engine.next(running))
        engine.restart()
        self.assertEqual(engine.next(running).obs_id, 99)

    def test_a_variety_is_found_without_its_rank(self):
        site = self.site(observation(1, its(1)))
        name = "Amanita muscaria var. guessowii"
        (prepared,) = self.drain(self.engine(site, FakeVision({1: vision((name, 0.8))}), dna(name)))
        self.assertEqual((prepared.target.taxon_id, prepared.target.name), (GUESSOWII["id"], GUESSOWII["name"]))
        self.assertTrue(prepared.assessment.automatic, prepared.assessment.review_reasons)

    def test_the_species_rather_than_the_complex_of_the_same_name(self):
        site = self.site(observation(1, its(1), TUBARIA_COMPLEX))
        name = TUBARIA["name"]
        (prepared,) = self.drain(self.engine(site, FakeVision({1: vision((name, 0.8))}), dna(name)))
        self.assertEqual((prepared.target.taxon_id, prepared.target.rank), (TUBARIA["id"], "species"))
        self.assertIsNone(prepared.target.disagreement)
        self.assertTrue(prepared.assessment.automatic, prepared.assessment.review_reasons)

    def test_a_complex_without_a_species_of_its_name_is_still_found(self):
        site = self.site(observation(1, its(1)))
        subject = site.load([1], running)[1]
        with mock.patch.object(self.inat, "get_taxa_autocomplete", return_value={"results": [TUBARIA_COMPLEX]}):
            self.assertEqual(site.resolve(TUBARIA["name"], subject, running)[0].taxon_id, TUBARIA_COMPLEX["id"])

    def test_your_id_of_the_complex_isnt_the_species(self):
        name = TUBARIA["name"]
        site = self.site(
            observation(1, its(1), identifications=[ident(LOGIN, TUBARIA_COMPLEX)]),
            observation(2, its(2), identifications=[ident(LOGIN, TUBARIA)]),
        )
        (prepared,) = self.drain(self.engine(site, FakeVision({1: vision((name, 0.8))}), dna(name)))
        self.assertEqual((prepared.obs_id, prepared.target.taxon_id), (1, TUBARIA["id"]))
        self.assertFalse(prepared.assessment.automatic)
        self.assertIn("(complex)", " ".join(prepared.assessment.review_reasons))
        self.assertEqual([p[:2] for p in self.passed], [(2, status.ALREADY)])

    def test_your_own_matching_id_is_passed_over_without_vision(self):
        mine = observation(1, its(1), identifications=[ident(LOGIN, MUSCARIA)])
        seen = FakeVision({})
        self.assertEqual(self.drain(self.engine(self.site(mine), seen)), [])
        self.assertEqual((seen.asked, self.passed[0][1]), ([], status.ALREADY))
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.ALREADY)

    def test_your_other_id_goes_to_review(self):
        mine = observation(1, its(1), identifications=[ident(LOGIN, PANTHERINA)])
        (prepared,) = self.drain(self.engine(self.site(mine), FakeVision({1: GOOD})))
        self.assertFalse(prepared.assessment.automatic)

    def test_a_sequence_that_is_not_its_costs_no_vision(self):
        none = {"status": "none", "others": []}
        site = self.site(observation(1, lsu(1)), observation(2, "see GenBank"))
        seen = FakeVision({})
        self.assertEqual(self.drain(self.engine(site, seen, none)), [])
        self.assertEqual({p[1] for p in self.passed}, {status.NOT_ITS})

    def test_the_find_cannot_confirm_itself(self):
        linked = link_to_mo(observation(1, its(1)), 55)
        self.drain(self.engine(self.site(linked), FakeVision({1: GOOD})))
        self.assertEqual(set(self.lookups[0][1]), {"inat:1", "mo:55"})

    def test_a_kept_answer_is_free(self):
        seen = FakeVision({}, kept={1: GOOD})
        self.assertEqual(len(self.drain(self.engine(self.site(observation(1, its(1))), seen))), 1)
        self.assertEqual(seen.asked, [])

    def test_an_exhausted_allowance_stops_and_loses_nothing(self):
        spent = MycomapVisionError("Allowance used up", status_code=429, code="quota_exceeded")
        seen = FakeVision({1: spent})
        engine = self.engine(self.site(observation(1, its(1))), seen)
        with self.assertRaises(EngineBlocked):
            engine.next(running)
        seen.answers[1] = GOOD
        self.assertEqual(engine.next(running).obs_id, 1)

    def outage(self, failures, *, kept_after=None):
        """An engine whose Vision breaks off that many times, and the pauses it makes."""
        seen = FakeVision({1: GOOD, 2: GOOD, 3: GOOD, 4: GOOD})
        errors = [
            MycomapVisionError("Bad gateway", status_code=502),
            MycomapVisionError("Gateway timeout", status_code=504),
            MycomapVisionError("Unreachable", code="unreachable"),
        ]
        broken = [errors[i % 3] for i in range(failures)]
        identify = seen.identify

        def ask(source, obs_id, token):
            if broken:
                seen.kept.update(kept_after or {})
                raise broken.pop(0)
            return identify(source, obs_id, token)

        seen.identify = ask
        engine = self.engine(self.site(*(observation(i, its(i)) for i in range(1, 5))), seen)
        pauses = []
        engine._wait = lambda seconds, _cancelled: pauses.append(seconds)
        return engine, seen, pauses

    def test_a_restart_of_the_server_is_waited_out(self):
        engine, _seen, pauses = self.outage(3)
        self.assertEqual([p.obs_id for p in self.drain(engine)], [4, 3, 2, 1])
        self.assertEqual((pauses, self.passed), ([10, 20, 40], []))

    def test_an_answer_kept_during_the_outage_is_not_asked_for_again(self):
        engine, seen, _pauses = self.outage(1, kept_after={4: GOOD})
        self.assertEqual(engine.next(running).obs_id, 4)
        self.assertEqual(seen.asked, [])

    def test_a_long_outage_stops_and_loses_nothing(self):
        engine, _seen, pauses = self.outage(5)
        with self.assertRaises(EngineBlocked):
            engine.next(running)
        self.assertEqual(pauses, [10, 20, 40, 80])
        self.assertEqual([p.obs_id for p in self.drain(engine)], [4, 3, 2, 1])
        self.assertEqual(self.passed, [])

    def test_one_failure_is_passed_over_and_left_for_another_run(self):
        seen = FakeVision({2: MycomapVisionError("Timed out"), 1: GOOD})
        engine = self.engine(self.site(observation(1, its(1)), observation(2, its(2))), seen)
        self.assertEqual([p.obs_id for p in self.drain(engine)], [1])
        self.assertEqual(self.passed[0][:2], (2, "failed"))
        self.assertIsNone(self.store.get("inat", LOGIN, 2))

    def test_reopening_reads_new_comments_but_not_vision(self):
        site = self.site(observation(1, its(1)))
        seen = FakeVision({1: GOOD})
        engine = self.engine(site, seen)
        (prepared,) = self.drain(engine)
        self.store.save("inat", LOGIN, 1, status=status.NEEDS_REVIEW, evidence=prepared.evidence())
        self.inat.observations[1]["comments"].append(comment("ann", "This sequence is contaminated"))
        again = engine.reopen(self.store.get("inat", LOGIN, 1), running)
        self.assertLess(again.assessment.score, prepared.assessment.score)
        self.assertEqual(seen.asked, [1])


class MOEngineTests(EngineCase):
    NAMES = [mo_name(20, "Amanita muscaria"), mo_name(21, "Amanita pantherina")]

    def site(self, *observations):
        self.mo = FakeMO(*observations, names=self.NAMES)
        self.genbank = FakeGenBank(OK123456=its(3), MK000001=lsu(9))
        self.warnings = []
        return MOSite(self.mo, LOGIN, 7, store=self.store, genbank=self.genbank, warn=self.warnings.append)

    def test_only_its_sequences_whatever_their_label(self):
        site = self.site(
            mo_observation(1, [{"id": 1, "locus": "LSU", "bases": lsu(1)}]),
            mo_observation(2, [
                {"id": 2, "locus": "MyLabel 42", "bases": ">x\n" + its(2)},
                {"id": 3, "locus": "tef1", "bases": lsu(3)},
            ]),
            mo_observation(3, [{"id": 4, "locus": "ITS", "archive": "UNITE", "accession": "UDB0123456"}]),
        )
        (prepared,) = self.drain(self.engine(site, FakeVision({2: GOOD})))
        self.assertEqual((prepared.obs_id, prepared.target.taxon_id), (2, 20))
        self.assertEqual([bases for bases, _x in self.lookups], [its(2)])
        self.assertTrue(prepared.subject.photos[0].urls[0][1].endswith("/images/1280/20.jpg"))

    def test_accessions_are_read_from_genbank_once(self):
        site = self.site(
            mo_observation(3, [{"id": 4, "locus": "whatever", "archive": "GenBank", "accession": "OK123456.1"}]),
            mo_observation(4, [{"id": 5, "locus": "ITS?", "archive": "ENA", "accession": "MK000001"}]),
            mo_observation(5, [{"id": 6, "locus": "x", "archive": "GenBank", "accession": "ZZ999999"}]),
        )
        (prepared,) = self.drain(
            self.engine(site, FakeVision({3: GOOD, 4: GOOD}), lambda b: dna() if b == its(3) else {"status": "none", "others": []})
        )
        self.assertEqual(prepared.obs_id, 3)
        self.assertEqual(self.lookups[-1][0], its(3))
        asked = sorted(a for batch in self.genbank.asked for a in batch)
        self.assertEqual(asked, ["MK000001", "OK123456", "ZZ999999"])

    def test_genbank_trouble_leaves_them_for_later(self):
        site = self.site(
            mo_observation(3, [{"id": 4, "archive": "GenBank", "accession": "OK123456"}]),
            mo_observation(2, [{"id": 2, "bases": its(2)}]),
        )
        self.genbank.down = True
        self.assertEqual([p.obs_id for p in self.drain(self.engine(site, FakeVision({2: GOOD})))], [2])
        self.assertTrue(self.warnings)
        self.assertIsNone(self.store.get("mo", LOGIN, 3))

    def test_the_linked_record_is_checked_by_vision_too(self):
        site = self.site(mo_observation(1, [{"id": 1, "bases": its(1)}], external_links=link_to_inat(500)))
        for there, same in ((GOOD, True), (vision(("Russula emetica", 0.9)), False)):
            inat = INatSite(FakeINat(observation(500 if same else 501, "")), LOGIN, lambda: "jwt")
            if not same:
                site.client.observations_by_id[1]["external_links"] = link_to_inat(501)
            seen = FakeVision({1: GOOD, 500: there, 501: there})
            (prepared,) = self.drain(self.engine(site, seen, other=inat))
            self.assertEqual((prepared.linked.same, prepared.assessment.automatic), (same, same))
            self.assertEqual(prepared.linked.target.taxon_id, MUSCARIA["id"])

    def test_a_shared_linked_record_uses_vision_once(self):
        engine = self.engine(INatSite(FakeINat(), LOGIN, lambda: "jwt"), FakeVision({55: GOOD}))
        answer, both = engine.vision.identify, threading.Barrier(2)

        def slowly(*args):
            time.sleep(0.05)
            return answer(*args)

        engine.vision.identify = slowly

        def ask():
            both.wait()
            engine.ask_vision(55, running, source="mo")

        askers = [threading.Thread(target=ask) for _ in range(2)]
        for asker in askers:
            asker.start()
        for asker in askers:
            asker.join()
        self.assertEqual(engine.vision.asked, [55])

    def test_common_names_dont_hide_your_own_id(self):
        named = {**MUSCARIA, "preferred_common_name": "Fly Agaric"}
        obs = observation(1, its(1), identifications=[ident(LOGIN, named)])
        with mock.patch.object(StudyTaxon, "show_common_names", True):
            read = INatSite(FakeINat(obs), LOGIN, lambda: "jwt").load([1], running)[1]
        self.assertEqual(read.my_identifications[0].name, "Amanita muscaria")

    def test_linked_records_are_read_together(self):
        ids = range(1, 11)
        mo = FakeMO(*(mo_observation(100 + i, []) for i in ids), names=self.NAMES)
        other = MOSite(mo, LOGIN, 7, store=self.store, genbank=FakeGenBank())
        inat = FakeINat(*(link_to_mo(observation(i, its(i)), 100 + i) for i in ids))
        seen = FakeVision({i: GOOD for i in (*ids, *(100 + i for i in ids))})
        found = self.drain(self.engine(INatSite(inat, LOGIN, lambda: "jwt"), seen, other=other))
        self.assertEqual([p.linked.subject.obs_id for p in found], [110 - i for i in range(10)])
        self.assertEqual(mo.reads, 1)

    def test_only_a_real_link_counts(self):
        several = mo_observation(1, [{"id": 1, "bases": its(1)}], external_links=[*link_to_inat(500), *link_to_inat(501)])
        notes = mo_observation(2, [{"id": 2, "bases": its(2)}], notes="like https://www.inaturalist.org/observations/500")
        inat = INatSite(FakeINat(observation(500, "")), LOGIN, lambda: "jwt")
        found = self.drain(self.engine(self.site(several, notes), FakeVision({1: GOOD, 2: GOOD}), other=inat))
        self.assertEqual([(p.linked, p.linked_id) for p in found], [(None, 0), (None, 0)])

    def test_two_its_sequences_that_disagree(self):
        site = self.site(mo_observation(1, [{"id": 1, "bases": its(1)}, {"id": 2, "bases": its(2)}]))

        def answer(bases):
            return dna() if bases == its(1) else dna("Russula emetica")

        (prepared,) = self.drain(self.engine(site, FakeVision({1: GOOD}), answer))
        self.assertFalse(prepared.assessment.automatic)

    def test_my_vote_counts_as_my_id(self):
        voted = mo_observation(
            1, [{"id": 1, "bases": its(1)}],
            namings=[{"id": 5, "name": self.NAMES[0], "owner": {"id": 99, "login_name": "ann"}, "confidence": 2}],
            votes=[{"naming_id": 5, "confidence": 3, "owner": {"id": 7}}],
        )
        self.assertEqual(self.drain(self.engine(self.site(voted), FakeVision({}))), [])
        self.assertEqual(self.passed[0][1], status.ALREADY)

    def test_a_variety_spelled_as_on_inaturalist(self):
        site = self.site(mo_observation(1, [{"id": 1, "bases": its(1)}]))
        subject = site.load([1], running)[1]
        self.mo.name_records.append(mo_name(31, "Amanita muscaria var. guessowii"))
        self.assertEqual(site.resolve("Amanita muscaria guessowii", subject, running)[0].taxon_id, 31)

    def test_deprecated_and_missing_names(self):
        site = self.site(mo_observation(1, [{"id": 1, "bases": its(1)}]))
        subject = site.load([1], running)[1]
        self.assertEqual(site.resolve("Amanita unheard", subject, running)[0], None)
        self.mo.name_records.append(mo_name(30, "Amanita vetusta", deprecated=True))
        self.assertIn("deprecated", site.resolve("Amanita vetusta", subject, running)[1])


class MONamerTests(unittest.TestCase):
    def setUp(self):
        self.mo = FakeMO(mo_observation(1, []), names=[mo_name(20, "Amanita muscaria")])
        self.namer = MONamer(self.mo, 7, "key")

    def apply(self, **extra):
        return self.namer.apply(1, 20, running, reason="DNA", **extra)

    def test_propose_then_delete(self):
        ref = self.apply()
        self.assertTrue(ref["created"])
        self.assertEqual(self.mo.writes, [("propose", 1, 20, 3.0, "DNA")])
        self.assertEqual(self.namer.remove(1, ref, recent=True, cancelled=running), "")
        self.assertEqual(self.mo.observations_by_id[1]["namings"], [])

    def test_vote_for_someone_elses_proposal_and_restore(self):
        obs = self.mo.observations_by_id[1]
        obs["namings"] = [{"id": 5, "name": mo_name(20, "Amanita muscaria"), "owner": {"id": 99}, "confidence": 1}]
        obs["votes"] = [{"naming_id": 5, "confidence": 1, "owner": {"id": 7}}]
        ref = self.apply()
        self.assertEqual((ref["created"], ref["previous_vote"]), (False, 1.0))
        self.namer.remove(1, ref, recent=True, cancelled=running)
        self.assertEqual(self.mo.writes, [("vote", 1, 5, 3.0), ("vote", 1, 5, 1.0)])

    def test_a_name_others_like_keeps_only_their_votes(self):
        ref = self.apply()
        self.mo.locked.add(ref["naming_id"])
        self.assertIn("kept", self.namer.remove(1, ref, recent=True, cancelled=running))
        self.assertEqual(self.mo.observations_by_id[1]["votes"], [])

    def test_a_plain_answer_needs_no_further_reading(self):
        snapshot = self.mo.observation(1, running)["results"][0]
        reads = self.mo.reads
        ref = self.apply(snapshot=snapshot)
        self.namer.remove(1, ref, recent=True, cancelled=running)
        self.assertEqual(self.mo.reads, reads)
        self.assertEqual(len(self.mo.writes), 2)

    def test_a_lost_answer_is_settled_by_reading(self):
        self.mo.drop_answer = True
        self.assertTrue(self.apply()["created"])
        self.assertEqual(len(self.mo.writes), 1)

    def someone_elses_name(self, *votes):
        obs = self.mo.observations_by_id[1]
        obs["namings"] = [{"id": 5, "name": mo_name(20, "Amanita muscaria"), "owner": {"id": 99}, "confidence": 1}]
        obs["votes"] = [{"naming_id": 5, "confidence": c, "owner": owner} for c, owner in votes]
        return obs

    def test_an_anonymous_vote_confirms_nothing(self):
        self.someone_elses_name((3.0, None))
        self.mo.lost = True
        with self.assertRaises(MOWriteUncertain):
            self.apply()

    def test_a_hidden_earlier_vote_is_not_dropped_silently(self):
        self.someone_elses_name((2.0, None))
        ref = self.apply()
        self.assertIn("anonymously", self.namer.remove(1, ref, recent=True, cancelled=running))
        self.someone_elses_name((-1.0, None))
        self.assertIn("anonymously", self.namer.remove(1, self.apply(), recent=True, cancelled=running))
        # Also when another name takes its place.
        self.mo.name_records.append(mo_name(21, "Amanita pantherina"))
        self.someone_elses_name((2.0, None))
        ref = self.namer.apply(1, 21, running, reason="DNA", earlier=self.unconfirmed())
        self.assertIn("anonymously", ref["left"])
        # With nothing hidden there is nothing to say.
        self.someone_elses_name((2.0, {"id": 99}))
        self.assertEqual(self.namer.remove(1, self.apply(), recent=True, cancelled=running), "")

    def test_an_anonymous_account_can_still_confirm_its_own_proposal(self):
        self.mo.anonymous = self.mo.drop_answer = True
        self.assertTrue(self.apply()["created"])

    def test_a_vote_that_may_still_be_there_is_not_called_removed(self):
        self.someone_elses_name()
        self.mo.anonymous = True
        ref = self.apply()
        self.mo.lost = True
        with self.assertRaises(MOWriteUncertain):
            self.namer.remove(1, ref, recent=True, cancelled=running)

    def unconfirmed(self):
        """It goes through, but neither the answer nor the check arrives."""
        snapshot = self.mo.observation(1, running)["results"][0]
        self.mo.drop_answer = self.mo.down = True
        with self.assertRaises(MOWriteUncertain) as caught:
            self.apply(snapshot=snapshot)
        self.mo.drop_answer = self.mo.down = False
        return caught.exception.pending

    def test_trying_again_remembers_the_vote_from_before(self):
        self.someone_elses_name((1, {"id": 7}))
        ref = self.apply(earlier=self.unconfirmed())
        self.assertEqual((ref["created"], ref["previous_vote"]), (False, 1.0))
        self.namer.remove(1, ref, recent=True, cancelled=running)
        self.assertEqual(self.mo.writes, [("vote", 1, 5, 3.0), ("vote", 1, 5, 1.0)])

    def test_trying_again_remembers_that_the_name_is_ours(self):
        ref = self.apply(earlier=self.unconfirmed())
        self.assertEqual(len(self.mo.writes), 1)
        self.namer.remove(1, ref, recent=True, cancelled=running)
        self.assertEqual(self.mo.observations_by_id[1]["namings"], [])

    def test_a_name_that_went_through_earlier_keeps_its_time(self):
        pending = {**self.unconfirmed(), "at": 1000.0}
        self.assertEqual(self.apply(earlier=pending)["at"], 1000.0)
        # Sent now, if it hadn't gone through.
        self.mo.observations_by_id[1].update(namings=[], votes=[])
        self.assertGreater(self.apply(earlier=pending)["at"], 1000.0)

    def test_a_negative_vote_can_be_restored(self):
        self.someone_elses_name((-1.0, {"id": 7}))
        ref = self.apply()
        self.mo.drop_answer = True
        self.namer.remove(1, ref, recent=True, cancelled=running)
        self.assertEqual(self.mo.writes[-1], ("vote", 1, 5, -1.0))

    def test_another_name_replaces_an_unconfirmed_one(self):
        self.mo.name_records.append(mo_name(21, "Amanita pantherina"))
        self.namer.apply(1, 21, running, reason="DNA", earlier=self.unconfirmed())
        self.assertEqual([n["name"]["id"] for n in self.mo.observations_by_id[1]["namings"]], [21])

    def test_an_unconfirmed_write_is_never_repeated(self):
        self.mo.create_naming = lambda *a, **k: {"results": []}
        with self.assertRaises(MOWriteUncertain):
            self.apply()

    def test_automatic_naming_stops_if_you_named_it_meanwhile(self):
        self.mo.observations_by_id[1]["namings"] = [
            {"id": 6, "name": mo_name(21, "Amanita pantherina"), "owner": {"id": 7}, "confidence": 2}
        ]
        with self.assertRaises(RuntimeError):
            self.apply(only_if_new=True)
        self.assertEqual(self.mo.writes, [])


if __name__ == "__main__":
    unittest.main()
