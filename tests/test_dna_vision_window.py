"""DNA + Vision ID end to end: the real window, engine, store and Identify journal
against stand-ins for the sites."""

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from dna_vision_fakes import (
    AMANITA,
    LOGIN,
    MUSCARIA,
    PANTHERINA,
    FakeGenBank,
    FakeINat,
    FakeMO,
    FakeVision,
    dna,
    ident,
    its,
    link_to_inat,
    link_to_mo,
    mo_name,
    mo_observation,
    now,
    observation,
    vision,
)
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QMessageBox

from observation_workbench.api.mycomap_vision import MycomapVisionError
from observation_workbench.reconciliation.mo_client import MOAPIError
from observation_workbench.services import dna_vision_store as status
from observation_workbench.services.dna_vision import Target
from observation_workbench.services.dna_vision_engine import (
    DNAVisionEngine,
    INatSite,
    MONamer,
    MOSite,
)
from observation_workbench.services.dna_vision_store import DNAVisionStore
from observation_workbench.services.identify_actions import IdentifyActionManager
from observation_workbench.storage.cache_db import CacheDB
from observation_workbench.ui import dna_vision_window as ui
from observation_workbench.ui.dna_vision_dialogs import DNAVisionConfig

GOOD = vision(("Amanita muscaria", 0.8), ("Amanita pantherina", 0.1))
POOR = vision(("Russula emetica", 0.8))
WRONG = Target(PANTHERINA["id"], PANTHERINA["name"])


class WindowCase(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.db = CacheDB(self.dir / "metadata.db")
        self.store = DNAVisionStore(self.dir / "dna_vision.db")
        self.addCleanup(self.store.close)
        self.settings = mock.Mock(cache_dir=self.dir, mycomap_vision_token="token")
        taxonomy = mock.Mock(ready=False)
        for patch in (
            mock.patch.object(ui, "shared_local_taxonomy", return_value=taxonomy),
            mock.patch.object(ui, "_VERIFY_DELAY_MS", 10),
            mock.patch.object(ui, "_SETTLE_SECONDS", 0),
            mock.patch.object(ui.DNAVisionWindow, "_chime"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.windows = []
        self.addCleanup(self.close_all)

    def close_all(self):
        for window in self.windows:
            window.close()
        QThreadPool.globalInstance().waitForDone(5000)
        for _ in range(5):
            self.app.processEvents()

    def until(self, condition, seconds=10):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.005)

    def build(self, source, site, seen, answer=None, *, count=5, login=LOGIN, other=None):
        engine = DNAVisionEngine(
            site, self.store, lambda: "token", other=other, vision=seen, lookup=lambda b, x: dict(answer or dna())
        )
        window = ui.DNAVisionWindow(
            DNAVisionConfig(
                source, count, mo_login=LOGIN, mo_api_key="key" if other else ""
            ),
            login=login,
            settings=self.settings,
            client=getattr(self, "inat", None),
            cache=mock.Mock(get=mock.Mock(return_value=None)),
            store=self.store,
            manager=getattr(self, "manager", None) or mock.Mock(),
            read_token=lambda: "jwt",
            pending=lambda: None,
            mo_client=getattr(self, "mo", None),
            engine=engine,
        )
        self.windows.append(window)
        return window


class INatWindowTests(WindowCase):
    def start(self, seen, *observations, **options):
        self.inat = FakeINat(*observations)
        self.manager = IdentifyActionManager(
            self.inat, self.db, lambda: SimpleNamespace(api_token="jwt", login=LOGIN)
        )
        site = INatSite(self.inat, LOGIN, lambda: "jwt")
        self.seen = FakeVision(seen)
        return self.build("inat", site, self.seen, **options)

    def settled(self, window):
        return not window.automatic and not any(e.busy for e in window.entries.values())

    def test_a_run_posts_agreements_and_sets_the_rest_aside(self):
        window = self.start(
            {1: GOOD, 2: POOR, 3: GOOD}, *(observation(i, its(i)) for i in (1, 2, 3))
        )
        self.until(lambda: self.settled(window))
        self.assertEqual(
            sorted(self.inat.writes),
            [("identify", 1, MUSCARIA["id"], None), ("identify", 3, MUSCARIA["id"], None)],
        )
        self.assertEqual((window.review_list.count(), window.done_list.count()), (1, 2))
        self.assertEqual(self.store.get("inat", LOGIN, 3).status, status.IDENTIFIED)
        self.assertIsNotNone(self.store.get("inat", LOGIN, 3).posted_at)
        # The doubtful one is on screen, with the sound played once.
        self.assertEqual(window.current.obs_id, 2)
        window._chime.assert_called_once()

    def test_it_stops_at_the_number_asked_for(self):
        window = self.start(
            {i: GOOD for i in range(1, 5)}, *(observation(i, its(i)) for i in range(1, 5)), count=2
        )
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 2)
        # The rest were prepared meanwhile, and wait without being posted.
        self.until(lambda: not window.working)
        self.assertEqual((len(window.ready), len(self.inat.writes)), (2, 2))
        self.assertIsNone(self.store.get("inat", LOGIN, window.ready[0].obs_id))
        window._toggle_run()
        self.until(lambda: self.settled(window))
        self.assertEqual({w[1] for w in self.inat.writes}, {1, 2, 3, 4})
        self.assertEqual(sorted(self.seen.asked), [1, 2, 3, 4])

    def test_ten_percent_is_enough_even_when_another_name_is_first(self):
        first = ("Amanita pantherina", 0.7)
        window = self.start(
            {1: vision(first, ("Amanita muscaria", 0.09)), 2: vision(first, ("Amanita muscaria", 0.1))},
            *(observation(i, its(i)) for i in (1, 2)),
        )
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.writes, [("identify", 2, MUSCARIA["id"], None)])
        self.assertEqual(self.store.get("inat", LOGIN, 2).status, status.IDENTIFIED)
        self.assertEqual(window.current.obs_id, 1)
        window._approve()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.APPROVED)
        self.assertEqual(self.inat.mine(1), [("Amanita muscaria", True)])

    def waiting(self, *ids, seen=GOOD, **values):
        """Set aside by an earlier session."""
        for obs_id in ids:
            self.store.save(
                "inat", LOGIN, obs_id, status=status.NEEDS_REVIEW, name="Amanita muscaria", score=60,
                evidence={"dna": dna(), "assessment": {"score": 60, "review_reasons": ["an old rule"]}}, **values,
            )
            self.store.save_vision_answer("inat", obs_id, seen)

    def test_a_run_starts_with_what_is_waiting_and_good_enough(self):
        self.waiting(1, 2)
        self.waiting(3, seen=POOR)
        window = self.start({i: GOOD for i in (8, 9)}, *(observation(i, its(i)) for i in (1, 2, 3, 8, 9)), count=3)
        self.until(lambda: self.settled(window))
        posted = [w[1] for w in self.inat.writes]
        self.assertEqual((set(posted[:2]), len(posted)), ({1, 2}, 3))
        self.assertIn(posted[2], (8, 9))
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.IDENTIFIED)
        self.assertEqual(self.store.get("inat", LOGIN, 3).status, status.NEEDS_REVIEW)
        self.assertEqual((window.review_list.count(), window.done_list.count()), (1, 3))
        self.assertFalse({1, 2, 3} & set(self.seen.asked))

    def test_waiting_ones_go_before_new_ones_that_are_ready(self):
        ids = range(1, 15)
        window = self.start({i: GOOD for i in ids}, *(observation(i, its(i)) for i in ids), observation(20, its(20)), count=1)
        self.until(lambda: self.settled(window) and len(window.ready) == ui._AHEAD)
        self.waiting(20)
        row = self.store.get("inat", LOGIN, 20)
        window.entries[20] = ui._Entry(20, row.status, row.name, row=row, account=LOGIN)
        window._place(window.entries[20])
        window._toggle_run()
        self.until(lambda: self.settled(window))
        self.assertEqual([w[1] for w in self.inat.writes][1:], [20])

    def test_a_waiting_one_is_judged_as_it_is_now(self):
        self.waiting(1, 2, 3)
        window = self.start(
            {},
            observation(1, its(1), identifications=[ident(LOGIN, PANTHERINA)]),
            observation(2, its(2), identifications=[ident(LOGIN, MUSCARIA)]),
            # 3 is gone from the site
        )
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.writes, [])
        states = {i: self.store.get("inat", LOGIN, i).status for i in (1, 2, 3)}
        self.assertEqual(states, {1: status.NEEDS_REVIEW, 2: status.ALREADY, 3: status.NEEDS_REVIEW})
        self.assertIn("You already identified", window.entries[1].prepared.assessment.review_reasons[0])

    def test_what_failed_or_was_taken_back_is_left_to_the_user(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.inat.refuse_posts = True
        self.until(lambda: window.problems)
        window._leave()
        self.until(lambda: self.settled(window))
        self.inat.refuse_posts = False
        window._toggle_run()
        self.until(lambda: self.settled(window))
        window.close()
        # Nor does the next session try it again by itself.
        again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen)
        self.until(lambda: self.settled(again))
        self.assertEqual(self.inat.mine(1), [])
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.NEEDS_REVIEW)

    def beaten_to_it(self, act):
        """A waiting one is ready to post when the user settles it; then a run starts."""
        self.waiting(1)
        window = self.start({}, observation(1, its(1)))
        with mock.patch.object(window, "_next_ready", return_value=None):
            self.until(lambda: window.ready and self.settled(window))
            window._item_clicked(window.items[1])
            self.until(lambda: window.current is window.entries[1] and window.entries[1].prepared)
        self.assertEqual([p.obs_id for p in window.ready], [1])
        act(window)
        window._toggle_run()
        self.until(lambda: self.settled(window))
        return self.store.get("inat", LOGIN, 1).status

    def test_a_waiting_one_that_the_user_names_first(self):
        outcome = self.beaten_to_it(lambda window: window._apply(window.entries[1], WRONG))
        self.assertEqual((outcome, self.inat.mine(1)), (status.APPROVED, [("Amanita pantherina", True)]))
        self.assertEqual(len(self.inat.writes), 1)

    def test_a_waiting_one_that_the_user_skips_first(self):
        outcome = self.beaten_to_it(lambda window: window._skip())
        self.assertEqual((outcome, self.inat.writes), (status.SKIPPED, []))

    def test_a_recent_id_is_deleted_and_replaced(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual([w[0] for w in self.inat.writes], ["identify", "delete", "identify"])
        # No trace of the first ID, not even as withdrawn.
        self.assertEqual(self.inat.mine(1), [("Amanita pantherina", True)])
        row = self.store.get("inat", LOGIN, 1)
        self.assertEqual((row.status, row.name), (status.CORRECTED, "Amanita pantherina"))

    def test_an_id_whose_answer_was_lost_can_still_be_deleted(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.inat.lose_answers = True
        self.until(lambda: self.settled(window))
        self.inat.lose_answers = False
        self.assertTrue(window.entries[1].posted_at)
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(1), [("Amanita pantherina", True)])  # no trace of the first

    def test_an_id_confirmed_a_day_later_is_not_deleted(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.inat.lose_answers = True
        with mock.patch.object(ui.DNAVisionWindow, "_check_later"):
            self.until(lambda: self.inat.writes and not self.manager._running)
            self.app.processEvents()
        window.close()
        self.inat.lose_answers = False
        action = window.entries[1].action_id
        yesterday = time.time() - 25 * 3600
        self.inat.observations[1]["identifications"][-1]["created_at"] = now(-25 * 3600)
        conn = self.db._conn()
        conn.execute("UPDATE identify_actions SET attempt_started_at=? WHERE local_action_id=?", (yesterday, action))
        self.manager.verify_again(action)
        self.until(lambda: self.manager.actions_for_observation(1)[0]["state"] == "confirmed")
        again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen)
        self.assertAlmostEqual(again.entries[1].posted_at, yesterday, delta=1)

    def test_retrying_an_unconfirmed_replacement_keeps_the_older_id(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        entry = window.entries[1]
        entry.posted_at -= 25 * 3600
        with mock.patch.object(window, "_dispatch"):
            window._apply(entry, WRONG)
            entry.busy = ""  # as after the last check that couldn't confirm it
            entry.retry_post()
        self.assertEqual(entry.previous["name"], "Amanita muscaria")
        self.assertTrue(entry.previous["posted_at"])

    def test_an_id_over_a_day_old_is_superseded(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        window.entries[1].posted_at -= 25 * 3600
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(1), [("Amanita muscaria", False), ("Amanita pantherina", True)])

    def test_the_older_id_is_not_forgotten_when_its_replacement_fails_later(self):
        for reopened_first in (False, True):
            with self.subTest(reopened_first=reopened_first):
                window = self.start({1: GOOD}, observation(1, its(1)))
                self.until(lambda: self.settled(window))
                entry, self.inat.gate = window.entries[1], threading.Event()
                self.addCleanup(self.inat.gate.set)
                entry.posted_at -= 25 * 3600
                before = self.store.get("inat", LOGIN, 1)
                self.inat.refuse_posts = True
                window._apply(entry, WRONG)
                undecided = entry.action_id
                window.close()
                site = INatSite(self.inat, LOGIN, lambda: "jwt")
                again = self.build("inat", site, self.seen) if reopened_first else None
                self.inat.gate.set()
                self.until(lambda: next(  # noqa: B023
                    a["state"] for a in self.manager.actions_for_observation(1) if a["local_action_id"] == undecided  # noqa: B023
                ) == "failed_terminal")
                again = again or self.build("inat", site, self.seen)
                self.app.processEvents()
                row, now_ = self.store.get("inat", LOGIN, 1), again.entries[1]
                self.assertEqual((row.name, row.write_ref), (before.name, before.write_ref))
                self.assertEqual((now_.name, now_.status), ("Amanita muscaria", status.IDENTIFIED))
                self.assertIn("still Amanita muscaria", now_.note)
                again.close()
                self.store._conn.execute("DELETE FROM reviewed_inat")
                self.store._conn.commit()

    def leftover_post(self):
        """The window closed, and then the ID turned out not to have been applied."""
        with mock.patch.object(ui.DNAVisionWindow, "_dispatch"):
            window = self.start({1: GOOD}, observation(1, its(1)))
            self.until(lambda: 1 in window.entries and window.entries[1].action_id)
            action = window.entries[1].action_id
            window.close()
        self.db.transition_identify_action(action, ("queued",), "submitting")
        self.db.transition_identify_action(action, ("submitting",), "failed_retryable")
        again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen)
        self.until(lambda: self.settled(again))
        again._item_clicked(again.items[1])
        self.until(lambda: again.current is again.entries[1])
        return again

    def test_a_leftover_post_can_be_sent_again(self):
        for target in (Target(MUSCARIA["id"], MUSCARIA["name"]), WRONG):
            with self.subTest(target.name):
                window = self.leftover_post()
                window._apply(window.entries[1], target)
                self.until(lambda: self.settled(window))
                self.assertEqual(self.inat.mine(1), [(target.name, True)])
                states = [a["state"] for a in self.manager.actions_for_observation(1)]
                self.assertNotIn("failed_retryable", states)  # or it could be sent later
                window.close()
                self.store._conn.execute("DELETE FROM reviewed_inat")
                self.store._conn.commit()

    def test_a_leftover_post_can_be_dropped(self):
        window = self.leftover_post()
        window._replace(window.entries[1], None)
        self.assertEqual((window.entries[1].status, self.inat.writes), (status.NEEDS_REVIEW, []))

    def test_a_refused_deletion_still_posts_the_right_name(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        self.inat.fail_delete = True
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(1)[-1], ("Amanita pantherina", True))
        self.assertIn("couldn’t be deleted", window.entries[1].note)

    def test_deleting_without_a_new_name(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        window._show(window.entries[1])
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window._delete()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(1), [])
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.REMOVED)

    def test_correcting_an_id_that_is_still_being_sent(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: 1 in window.entries)
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window) and window.entries[1].status == status.CORRECTED)
        self.assertEqual(self.inat.mine(1), [("Amanita pantherina", True)])

    def test_a_coarser_name_picked_by_hand_disagrees(self):
        window = self.start({1: POOR}, observation(1, its(1), MUSCARIA))
        self.until(lambda: self.settled(window))
        window._apply(window.entries[1], Target(AMANITA["id"], AMANITA["name"]))
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.writes, [("identify", 1, AMANITA["id"], True)])

    def slow_lookup(self):
        """A name lookup that waits for the event."""
        window = self.start({1: POOR, 2: POOR}, *(observation(i, its(i)) for i in (1, 2)))
        self.until(lambda: self.settled(window) and window.current)
        gate, resolve = threading.Event(), window.engine.site.resolve
        self.addCleanup(gate.set)
        window.engine.site.resolve = lambda *a: gate.wait(10) and resolve(*a)
        window._use_name(window.current, "Amanita pantherina")
        return window, gate

    def test_a_late_name_lookup_cannot_undo_a_skip(self):
        window, gate = self.slow_lookup()
        skipped = window.current
        window._skip()
        gate.set()
        self.until(lambda: not window._jobs)
        self.assertEqual((self.inat.writes, skipped.status), ([], status.SKIPPED))

    def test_a_late_name_lookup_is_dropped_after_moving_on(self):
        window, gate = self.slow_lookup()
        window._show(next(e for e in window.entries.values() if e is not window.current))
        self.assertIn("moved on", window.statusBar().currentMessage())
        gate.set()
        self.until(lambda: not window._jobs)
        self.assertEqual(self.inat.writes, [])

    def test_a_late_name_lookup_is_dropped_when_the_next_one_cannot_be_read(self):
        window, gate = self.slow_lookup()
        other = next(e for e in window.entries.values() if e is not window.current)
        other.prepared = None
        with mock.patch.object(window.engine, "reopen", side_effect=RuntimeError("gone")):
            window._item_clicked(window.items[other.obs_id])
            self.until(lambda: window.current is other)
        gate.set()
        self.until(lambda: not window._jobs)
        self.assertEqual(self.inat.writes, [])

    def reopened_during_a_deletion(self, target):
        """The window closes while iNaturalist is deleting the old ID."""
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        gate, delete = threading.Event(), self.inat.delete_identification_v2
        self.addCleanup(gate.set)
        self.inat.delete_identification_v2 = lambda *a: gate.wait(10) and delete(*a)
        window._replace(window.entries[1], target)
        window.close()
        again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen)
        self.assertIn("isn’t confirmed", again.entries[1].note)
        gate.set()
        self.until(lambda: not again.entries[1].undo_id)
        self.assertEqual(self.inat.mine(1), [])
        return again.entries[1], self.store.get("inat", LOGIN, 1)

    def test_a_deletion_that_ends_in_the_next_session_is_recorded(self):
        entry, row = self.reopened_during_a_deletion(None)
        self.assertEqual((entry.status, row.status, row.posted_at), (status.REMOVED, status.REMOVED, None))

    def test_a_correction_that_was_cut_short_goes_back_for_review(self):
        entry, row = self.reopened_during_a_deletion(WRONG)
        self.assertEqual((entry.status, row.status), (status.NEEDS_REVIEW, status.NEEDS_REVIEW))
        self.assertIn("before a new one was posted", entry.note)

    def test_an_unfinished_deletion_is_taken_up_again(self):
        same = Target(MUSCARIA["id"], MUSCARIA["name"])
        for state, target in (("failed_retryable", WRONG), ("ambiguous", WRONG), ("ambiguous", same)):
            with self.subTest(state, target=target.name):
                window = self.start({1: GOOD}, observation(1, its(1)))
                self.until(lambda: self.settled(window))
                with mock.patch.object(window, "_dispatch"):
                    window._replace(window.entries[1], WRONG)
                undo = window.entries[1].undo_id
                window.close()
                self.db.transition_identify_action(undo, ("queued",), "submitting")
                self.db.transition_identify_action(undo, ("submitting",), state)
                if state == "ambiguous":  # it did go through
                    self.inat.observations[1]["identifications"].pop()
                again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen)
                self.assertEqual(again.entries[1].undo_id, undo)
                self.until(lambda: self.settled(again))
                again._item_clicked(again.items[1])
                self.until(lambda: again.current is again.entries[1])
                again._replace(again.entries[1], target)
                self.until(lambda: self.settled(again))
                self.assertEqual(self.inat.mine(1), [(target.name, True)])
                again.close()
                self.store._conn.execute("DELETE FROM reviewed_inat")
                self.store._conn.commit()

    def test_giving_up_on_an_unconfirmed_id_frees_the_run(self):
        window = self.start({i: GOOD for i in (1, 2)}, *(observation(i, its(i)) for i in (1, 2)))
        self.until(lambda: window.posting)
        entry = window.posting
        entry.busy, entry.posted_at = "checking…", None
        window._id_changed(entry, {"state": "tracking_cancelled"})
        self.assertEqual(entry.busy, "")
        self.assertIn("never confirmed", entry.note)
        entry.busy, entry.undo_id, entry.then = "checking…", 99, (None,)
        window._undo_changed(entry, {"state": "tracking_cancelled"})
        self.assertEqual((entry.busy, entry.undo_id), ("", 0))
        self.assertIn("deletion was never confirmed", entry.note)

    def test_an_id_you_made_meanwhile_is_respected(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        get = self.inat.get_observation_by_id

        def changed(obs_id, api_token=""):
            obs = self.inat.observations[obs_id]
            if len(obs["identifications"]) == 1:
                obs["identifications"].append(ident(LOGIN, PANTHERINA))
            return get(obs_id, api_token)

        self.inat.get_observation_by_id = changed
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.writes, [])
        self.assertEqual(window.entries[1].status, status.NEEDS_REVIEW)
        self.assertEqual(window.auto_done, 0)

    def test_looking_at_an_earlier_one_holds_the_run(self):
        window = self.start(
            {i: GOOD for i in range(1, 6)}, *(observation(i, its(i)) for i in range(1, 6))
        )
        self.until(lambda: window.auto_done >= 1)
        first = next(iter(window.items))
        window._item_clicked(window.items[first])
        done = window.auto_done
        # The workers go on, but nothing more is posted.
        self.until(lambda: not window.working and window.posting is None)
        for _ in range(20):
            self.app.processEvents()
        self.assertEqual((window.auto_done, window.current.obs_id), (done, first))
        self.assertEqual(len(window.ready), 5 - done)
        self.assertEqual(len(self.inat.writes), done)
        window._toggle_run()
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 5)

    def test_a_second_session_continues_and_keeps_the_lists(self):
        first = self.start({1: GOOD, 2: POOR}, observation(1, its(1)), observation(2, its(2)))
        self.until(lambda: self.settled(first))
        first.close()
        self.inat.observations[3] = observation(3, its(3))
        self.seen.answers[3] = GOOD
        site = INatSite(self.inat, LOGIN, lambda: "jwt")
        second = self.build("inat", site, self.seen)
        self.assertEqual((second.review_list.count(), second.done_list.count()), (1, 1))
        self.until(lambda: self.settled(second))
        self.assertEqual(sorted(self.seen.asked), [1, 2, 3])
        # The one left for review opens again without asking Vision.
        self.until(lambda: second.current is second.entries[2] and second.current.prepared is not None)
        second._skip()
        self.assertEqual(self.store.get("inat", LOGIN, 2).status, status.SKIPPED)
        # An ID from the earlier session can still be corrected.
        second._item_clicked(second.items[1])
        self.until(lambda: second.current is second.entries[1])
        second._apply(second.entries[1], WRONG)
        self.until(lambda: self.settled(second))
        self.assertEqual(self.inat.mine(1), [("Amanita pantherina", True)])

    def test_the_next_one_is_ready_but_waits_for_the_one_on_screen(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        window = self.start({i: GOOD for i in (1, 2, 3)}, *(observation(i, its(i)) for i in (1, 2, 3)))
        self.inat.gate = gate
        self.until(lambda: window.posting is not None and len(window.ready) == 2)
        shown = window.current
        for _ in range(30):
            self.app.processEvents()
        self.assertIs(window.current, shown)
        self.assertEqual((window.auto_done, self.inat.writes), (1, []))
        gate.set()
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 3)

    def test_a_refused_id_stops_the_run_until_the_user_acts(self):
        window = self.start({i: GOOD for i in (1, 2, 3)}, *(observation(i, its(i)) for i in (1, 2, 3)))
        self.inat.refuse_posts = True
        self.until(lambda: window.problems)
        window._chime.assert_called_with(alarm=True)
        self.until(lambda: not window.working)
        for _ in range(30):
            self.app.processEvents()
        failed = window.current
        self.assertTrue(window.paused and window.alert_box.isVisibleTo(window))
        self.assertIn("HTTP 422", window.alert_text.text())
        self.assertEqual((len(window.ready), window.auto_done), (2, 0))
        # Trying again fails again, and still nothing else is posted.
        window._try_again()
        self.until(lambda: window.problems)
        self.assertIs(window.current, failed)
        self.inat.refuse_posts = False
        window._try_again()
        self.until(lambda: self.settled(window))
        self.assertEqual((len(self.inat.writes), window.auto_done), (3, 3))
        self.assertFalse(window.alert_box.isVisibleTo(window))

    def test_leaving_a_refused_id_goes_on_with_the_next(self):
        window = self.start({i: GOOD for i in (1, 2)}, *(observation(i, its(i)) for i in (1, 2)))
        self.inat.refuse_posts = True
        self.until(lambda: window.problems)
        failed = window.current
        self.inat.refuse_posts = False
        window._leave()
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 1)
        self.assertEqual(failed.status, status.NEEDS_REVIEW)

    def test_another_name_after_a_refusal_goes_on_with_the_run(self):
        window = self.start({i: GOOD for i in (1, 2)}, *(observation(i, its(i)) for i in (1, 2)))
        self.inat.refuse_posts = True
        self.until(lambda: window.problems)
        failed = window.current
        self.inat.refuse_posts = False
        window._apply(failed, WRONG)
        self.assertIs(window.posting, failed)  # the next one waits for it
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 2)
        self.assertEqual(failed.status, status.APPROVED)

    def test_preparing_can_stop_while_posting_goes_on(self):
        spent = MycomapVisionError("Allowance used up", status_code=429, code="quota_exceeded")
        window = self.start({3: GOOD, 2: spent, 1: spent}, *(observation(i, its(i)) for i in (1, 2, 3)))
        self.until(lambda: window.paused and not window.working)
        self.assertEqual([w[1] for w in self.inat.writes], [3])
        self.assertIn("Allowance", window.activity.text())
        self.seen.answers.update({1: GOOD, 2: GOOD})
        window._toggle_run()
        self.until(lambda: self.settled(window))
        self.assertEqual(len(self.inat.writes), 3)

    def test_signing_out_stops_the_run(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.manager._auth_provider = lambda: SimpleNamespace(api_token="", login="")
        self.until(lambda: window.paused)
        self.assertEqual(self.inat.writes, [])


class MOWindowTests(WindowCase):
    def test_propose_correct_and_remember(self):
        names = [mo_name(20, "Amanita muscaria"), mo_name(21, "Amanita pantherina")]
        self.mo = FakeMO(mo_observation(1, [{"id": 1, "bases": its(1)}]), names=names)
        self.settings = mock.Mock(cache_dir=self.dir, mycomap_vision_token="token")
        window = self.build("mo", MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank()), FakeVision({1: GOOD}), login="")
        window.namer = MONamer(self.mo, 7, "key")
        done = lambda: not window.automatic and not any(e.busy for e in window.entries.values())  # noqa: E731
        self.until(done)
        self.assertEqual(self.mo.writes[0][:4], ("propose", 1, 20, 3.0))
        self.assertTrue(self.store.get("mo", LOGIN, 1).write_ref["created"])
        window._apply(window.entries[1], Target(21, "Amanita pantherina"))
        self.until(done)
        self.assertEqual(
            [n["name"]["name"] for n in self.mo.observations_by_id[1]["namings"]], ["Amanita pantherina"]
        )
        self.assertEqual(self.store.get("mo", LOGIN, 1).status, status.CORRECTED)
        self.assertEqual(self.store.counts("inat", LOGIN), {})


    def start(self):
        names = [mo_name(20, "Amanita muscaria"), mo_name(21, "Amanita pantherina"), mo_name(22, "Russula emetica")]
        if not hasattr(self, "mo"):
            self.mo = FakeMO(mo_observation(1, [{"id": 1, "bases": its(1)}]), names=names)
        window = self.build("mo", MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank()), FakeVision({1: GOOD}), login="")
        window.namer = MONamer(self.mo, 7, "key")
        return window

    def settled(self, window):
        done = not window.automatic or window.problems
        return done and not window._jobs and not any(e.busy for e in window.entries.values())

    def names(self):
        return [n["name"]["name"] for n in self.mo.observations_by_id[1]["namings"]]

    def held_removal(self):
        window = self.start()
        self.until(lambda: self.settled(window))
        gate, remove = threading.Event(), window.namer.remove
        self.addCleanup(gate.set)
        window.namer.remove = lambda *a, **k: gate.wait(10) and remove(*a, **k)
        window._apply(window.entries[1], Target(21, "Amanita pantherina"))
        return window, gate

    def test_the_last_choice_wins_while_the_old_name_is_removed(self):
        window, gate = self.held_removal()
        window._apply(window.entries[1], Target(22, "Russula emetica"))
        gate.set()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.names(), ["Russula emetica"])

    def test_deleting_wins_too(self):
        window, gate = self.held_removal()
        window._replace(window.entries[1], None)
        gate.set()
        self.until(lambda: self.settled(window))
        self.assertEqual((self.names(), window.entries[1].status), ([], status.REMOVED))

    def test_closing_during_a_removal_keeps_the_record_right(self):
        window, gate = self.held_removal()
        window.closed = True  # as closeEvent does; the request is already on its way
        gate.set()
        window.writes.waitForDone(5000)
        row = self.store.get("mo", LOGIN, 1)
        self.assertEqual((self.names(), row.status), ([], status.NEEDS_REVIEW))
        self.assertEqual((row.write_ref, row.posted_at), ({"tried": True}, None))

    def test_reopening_during_a_removal_shows_it(self):
        window, gate = self.held_removal()
        window.close()
        again = self.start()
        self.assertIn("wasn’t confirmed", again.entries[1].note)
        gate.set()
        window.writes.waitForDone(5000)

    def test_a_refusal_after_a_lost_deletion_keeps_the_doubt(self):
        window = self.start()
        self.until(lambda: self.settled(window))
        self.mo.drop_answer = self.mo.down = True  # the deletion goes through unseen
        with mock.patch.object(self.mo, "vote_on_naming", side_effect=MOAPIError("namings", 401, "bad key")):
            window._replace(window.entries[1], None)
            self.until(lambda: window.problems)
        self.mo.drop_answer = self.mo.down = False
        self.assertEqual(self.names(), [])
        self.assertTrue(self.store.get("mo", LOGIN, 1).write_ref["removing"])
        window._try_again()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.store.get("mo", LOGIN, 1).status, status.REMOVED)

    def test_an_unconfirmed_removal_is_remembered(self):
        window = self.start()
        self.until(lambda: self.settled(window))
        self.mo.drop_answer = self.mo.down = True
        window._replace(window.entries[1], None)
        self.until(lambda: window.problems)
        window.close()
        self.mo.drop_answer = self.mo.down = False
        again = self.start()
        self.assertIn("wasn’t confirmed", again.entries[1].note)
        self.until(lambda: self.settled(again))
        again._replace(again.entries[1], None)
        self.until(lambda: self.settled(again))
        self.assertEqual((self.names(), again.entries[1].status), ([], status.REMOVED))

    def test_the_same_name_can_be_given_again_after_an_unconfirmed_removal(self):
        window = self.start()
        self.until(lambda: self.settled(window))
        self.mo.drop_answer = self.mo.down = True
        window._replace(window.entries[1], None)
        self.until(lambda: window.problems)
        self.mo.drop_answer = self.mo.down = False
        self.assertEqual(self.names(), [])
        window._apply(window.entries[1], Target(20, "Amanita muscaria"))
        self.until(lambda: self.settled(window))
        self.assertEqual(self.names(), ["Amanita muscaria"])
        self.assertNotIn("removing", self.store.get("mo", LOGIN, 1).write_ref)

    def unconfirmed(self):
        """The name goes through, but neither the answer nor the check arrives."""
        window = self.start()
        self.mo.drop_answer = True
        create = self.mo.create_naming

        def then_down(*args, **kwargs):
            self.mo.down = True
            return create(*args, **kwargs)

        self.mo.create_naming = then_down
        self.until(lambda: window.problems)
        self.mo.down = self.mo.drop_answer = False
        self.mo.create_naming = create
        return window

    def test_a_crash_while_a_name_is_being_sent_can_still_be_undone(self):
        window, create, crashed = self.start(), self.mo.create_naming, []

        def crash(*args, **kwargs):
            create(*args, **kwargs)
            crashed.append(self.store.get("mo", LOGIN, 1))  # all that would be left
            window.closed = True
            raise MOAPIError("namings", 500, "gone")

        self.mo.create_naming = crash
        self.until(lambda: crashed and not window.writes.activeThreadCount())
        self.mo.create_naming = create
        self.store.save("mo", LOGIN, 1, status=crashed[0].status, write_ref=crashed[0].write_ref, posted_at=None)
        again = self.start()
        self.assertEqual(again.entries[1].status, status.NEEDS_REVIEW)
        self.until(lambda: self.settled(again))
        again._item_clicked(again.items[1])
        self.until(lambda: again.current is again.entries[1])
        again._approve()
        self.until(lambda: self.settled(again))
        self.assertEqual(self.names(), ["Amanita muscaria"])
        again._replace(again.entries[1], None)
        self.until(lambda: self.settled(again))
        self.assertEqual(self.names(), [])

    def test_a_refused_name_leaves_nothing_to_settle(self):
        window = self.start()
        self.mo.refuse = MOAPIError("namings", 422, "no")
        self.until(lambda: window.problems)
        self.assertEqual(self.store.get("mo", LOGIN, 1).write_ref, {"tried": True})

    def test_an_unconfirmed_name_goes_back_for_review(self):
        window = self.unconfirmed()
        window._leave()
        entry = window.entries[1]
        self.assertEqual(entry.status, status.NEEDS_REVIEW)
        self.assertIn("not confirmed", entry.note)
        window.close()
        # Also in the next session, which can still settle it and then undo it.
        again = self.start()
        self.assertEqual(again.entries[1].status, status.NEEDS_REVIEW)
        self.until(lambda: self.settled(again))
        again._item_clicked(again.items[1])
        self.until(lambda: again.current is again.entries[1])
        again._approve()
        self.until(lambda: self.settled(again))
        self.assertEqual((len(self.mo.writes), again.entries[1].status), (1, status.APPROVED))
        self.assertTrue(again.entries[1].write_ref["created"])

    def test_what_is_left_of_an_unconfirmed_name_is_shown(self):
        window = self.unconfirmed()
        self.mo.locked.add(self.mo.observations_by_id[1]["namings"][0]["id"])
        window._apply(window.entries[1], Target(21, "Amanita pantherina"))
        self.until(lambda: self.settled(window))
        self.assertIn("kept the old name", window.entries[1].note)
        self.assertNotIn("left", self.store.get("mo", LOGIN, 1).write_ref)

    def test_another_name_settles_an_unconfirmed_one(self):
        window = self.unconfirmed()
        window._apply(window.entries[1], Target(21, "Amanita pantherina"))
        self.until(lambda: self.settled(window))
        self.assertEqual(self.names(), ["Amanita pantherina"])


class LinkedWindowTests(WindowCase):
    """An ID and its copy on the other site stay in step."""

    NAMES = [mo_name(20, "Amanita muscaria"), mo_name(21, "Amanita pantherina")]

    def start(self, source, there=GOOD, *, names=None, refuse=None, wait=True):
        self.inat = FakeINat(link_to_mo(observation(500, its(1)), 55))
        self.mo = FakeMO(
            mo_observation(55, [{"id": 1, "bases": its(1)}], external_links=link_to_inat(500)),
            names=self.NAMES if names is None else names,
        )
        self.mo.refuse = refuse
        self.manager = IdentifyActionManager(
            self.inat, self.db, lambda: SimpleNamespace(api_token="jwt", login=LOGIN)
        )
        inat = INatSite(self.inat, LOGIN, lambda: "jwt")
        mo = MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank())
        on_inat = source == "inat"
        self.seen = FakeVision({500: GOOD if on_inat else there, 55: there if on_inat else GOOD})
        window = self.build(source, *((inat,) if on_inat else (mo,)), self.seen, other=mo if on_inat else inat)
        window.namer = MONamer(self.mo, 7, "key")
        if wait:
            self.until(lambda: self.settled(window))
        return window

    def settled(self, window):
        everything = [*window.entries.values(), *window.mirrors.values()]
        done = not window.automatic or window.problems
        return done and not window._jobs and not any(e.busy for e in everything)

    def mo_names(self):
        return [n["name"]["name"] for n in self.mo.observations_by_id[55]["namings"]]

    def test_inat_first_then_mo_with_full_confidence(self):
        window = self.start("inat")
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        self.assertEqual(self.mo.writes[0][:4], ("propose", 55, 20, 3.0))
        self.assertEqual(self.store.get("mo", LOGIN, 55).status, status.LINKED)
        self.assertEqual(self.store.known_ids("mo", LOGIN, [55]), {55})
        # A correction reaches both, and leaves no trace on either.
        window._apply(window.entries[500], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(500), [("Amanita pantherina", True)])
        self.assertEqual(self.mo_names(), ["Amanita pantherina"])
        with mock.patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            window._show(window.entries[500])
            window._delete()
        self.until(lambda: self.settled(window))
        self.assertEqual((self.inat.mine(500), self.mo_names()), ([], []))

    def test_mo_first_then_inat(self):
        window = self.start("mo")
        self.assertEqual(self.mo_names(), ["Amanita muscaria"])
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        window._apply(window.entries[55], Target(21, "Amanita pantherina"))
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(500), [("Amanita pantherina", True)])
        self.assertEqual([w[0] for w in self.inat.writes], ["identify", "delete", "identify"])

    def test_both_sites_are_posted_to_at_the_same_time(self):
        gate, started = threading.Event(), {"inat": threading.Event(), "mo": threading.Event()}
        self.addCleanup(gate.set)

        def held(site, post):
            def wait(*args, **kwargs):
                started[site].set()
                gate.wait(10)
                return post(*args, **kwargs)

            return wait

        with (
            mock.patch.object(FakeINat, "create_identification_v2", held("inat", FakeINat.create_identification_v2)),
            mock.patch.object(FakeMO, "create_naming", held("mo", FakeMO.create_naming)),
        ):
            window = self.start("inat", wait=False)
            # Neither can finish before both have begun.
            self.until(lambda: all(s.is_set() for s in started.values()))
            self.assertEqual((self.inat.writes, self.mo.writes), ([], []))
            self.assertIsNotNone(window.posting)
            gate.set()
            self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        self.assertEqual(self.mo_names(), ["Amanita muscaria"])

    def test_deleting_during_a_linked_name_lookup_leaves_nothing_busy(self):
        window = self.start("inat", vision(("Russula emetica", 0.9)))
        window._approve()
        self.until(lambda: self.settled(window))
        entry, gate = window.entries[500], threading.Event()
        self.addCleanup(gate.set)
        load = window.engine.other.load_linked
        window.engine.other.load_linked = lambda *a: gate.wait(10) and load(*a)
        window._sync_linked(entry, "Amanita pantherina", asked=True)
        self.assertTrue(entry.mirror.busy)
        window._sync_linked(entry, "")
        self.assertEqual(entry.mirror.busy, "")
        gate.set()
        self.until(lambda: self.settled(window))
        self.assertEqual((entry.mirror.busy, self.mo.writes), ("", []))

    def test_a_refusal_there_is_an_alert_here(self):
        window = self.start("inat", refuse=MOAPIError("namings", 500, "Mushroom Observer is down"))
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        self.assertIn("Mushroom Observer #55: Mushroom Observer is down", window.alert_text.text())
        self.assertTrue(window.problems and window.paused)
        self.mo.refuse = None
        window._try_again()
        self.until(lambda: self.settled(window) and not window.automatic)
        self.assertEqual(self.mo_names(), ["Amanita muscaria"])
        self.assertEqual(len(self.inat.writes), 1)

    def test_an_unconfirmed_copy_stays_visible_and_can_be_settled(self):
        window = self.start("inat", wait=False)
        create = self.mo.create_naming

        def then_down(*args, **kwargs):
            self.mo.down = self.mo.drop_answer = True
            return create(*args, **kwargs)

        self.mo.create_naming = then_down
        self.until(lambda: window.problems and self.settled(window))
        self.mo.down = self.mo.drop_answer = False
        self.mo.create_naming = create
        window._leave()
        window.close()
        again = self.build("inat", INatSite(self.inat, LOGIN, lambda: "jwt"), self.seen,
                           other=MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank()))
        again.namer = MONamer(self.mo, 7, "key")
        entry = again.entries[500]
        self.assertIn("not confirmed", again.items[500].text())
        self.assertEqual(again._color(entry), ui.AMBER)
        self.until(lambda: self.settled(again))
        again._item_clicked(again.items[500])
        self.until(lambda: again.current is entry)
        self.assertTrue(again._can_link(entry))
        again._identify_linked()
        self.until(lambda: self.settled(again))
        self.assertEqual((len(self.mo.writes), entry.mirror.is_posted), (1, True))
        self.assertTrue(entry.mirror.write_ref["created"])

    def test_the_copy_can_be_given_again_after_an_unconfirmed_removal(self):
        window = self.start("inat")
        self.until(lambda: self.settled(window))
        self.mo.drop_answer = self.mo.down = True
        window._sync_linked(window.entries[500], "")
        self.until(lambda: window.problems and self.settled(window))
        self.mo.drop_answer = self.mo.down = False
        self.assertEqual(self.mo_names(), [])
        window._drop_problem(window.entries[500])
        window._sync_linked(window.entries[500], "Amanita muscaria")
        self.until(lambda: self.settled(window))
        self.assertEqual(self.mo_names(), ["Amanita muscaria"])

    def test_changing_your_mind_about_a_deletion_reaches_the_copy(self):
        for source, removed_first in (("mo", False), ("mo", True), ("inat", False), ("inat", True)):
            with self.subTest(source, removed_first=removed_first):
                window = self.start(source)
                self.until(lambda: self.settled(window))
                entry = window.entries[500 if source == "inat" else 55]
                removal, lookup = threading.Event(), threading.Event()
                self.addCleanup(removal.set)
                self.addCleanup(lookup.set)
                load, remove = window.engine.other.load_linked, window.namer.remove
                delete = self.inat.delete_identification_v2
                window.engine.other.load_linked = lambda *a: lookup.wait(10) and load(*a)  # noqa: B023
                window.namer.remove = lambda *a, **k: removal.wait(10) and remove(*a, **k)  # noqa: B023
                self.inat.delete_identification_v2 = lambda *a: removal.wait(10) and delete(*a)  # noqa: B023
                name = entry.prepared.target
                window._replace(entry, None)
                window._sync_linked(entry, "")
                window._replace(entry, name)
                window._sync_linked(entry, name.name)
                if removed_first:
                    removal.set()
                    self.until(lambda: not entry.mirror.busy)
                    lookup.set()
                else:
                    lookup.set()
                    self.until(lambda: not entry.mirror.looking_up)
                    removal.set()
                self.until(lambda: self.settled(window))
                self.assertEqual(self.mo_names(), ["Amanita muscaria"])
                self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
                window.close()
                for table in ("reviewed_inat", "reviewed_mo"):
                    self.store._conn.execute(f"DELETE FROM {table}")
                self.store._conn.commit()

    def test_the_copy_gets_the_last_of_several_names(self):
        names = [*self.NAMES, mo_name(22, "Russula emetica")]
        window = self.start("inat", names=names)
        self.until(lambda: self.settled(window))
        entry, removal, lookup = window.entries[500], threading.Event(), threading.Event()
        self.addCleanup(removal.set)
        self.addCleanup(lookup.set)
        load, remove = window.engine.other.load_linked, window.namer.remove
        window.namer.remove = lambda *a, **k: removal.wait(10) and remove(*a, **k)
        window._sync_linked(entry, "Amanita pantherina")
        self.until(lambda: entry.mirror.busy and not entry.mirror.looking_up)
        window.engine.other.load_linked = lambda *a: lookup.wait(10) and load(*a)
        window._sync_linked(entry, "Russula emetica")
        window._sync_linked(entry, "Amanita pantherina")
        lookup.set()
        self.until(lambda: not entry.mirror.looking_up)
        removal.set()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.mo_names(), ["Amanita pantherina"])

    def test_the_run_waits_for_the_correction_of_the_copy(self):
        self.correct_during_a_run(paused_by_user=False)

    def test_it_waits_too_when_the_user_had_paused(self):
        self.correct_during_a_run(paused_by_user=True)

    def correct_during_a_run(self, paused_by_user):
        window = self.start("inat")
        self.until(lambda: self.settled(window))
        entry, gate = window.entries[500], threading.Event()
        self.addCleanup(gate.set)
        load = window.engine.other.load_linked
        window.engine.other.load_linked = lambda *a: gate.wait(10) and load(*a)
        window._show(entry)
        window._toggle_run()
        window._toggle_run() if paused_by_user else window._look_away()
        with mock.patch.object(window, "_advance") as advance:
            window._apply(entry, WRONG)
            if paused_by_user:
                window._toggle_run()
            self.until(lambda: not entry.busy and self.inat.mine(500) == [("Amanita pantherina", True)])
            for _ in range(20):
                self.app.processEvents()
            self.assertIs(window.posting, entry)  # the copy's name is still being looked up
            advance.reset_mock()
            gate.set()
            self.until(lambda: window.posting is None)
            advance.assert_called()
        self.assertEqual(self.mo_names(), ["Amanita pantherina"])

    def test_a_refused_correction_of_the_copy_can_be_asked_for_again(self):
        window = self.start("mo")
        self.until(lambda: self.settled(window))
        entry = window.entries[55]
        entry.mirror.posted_at -= 2 * 24 * 60 * 60  # too old to delete, so it is replaced
        self.inat.refuse_posts = True
        window._apply(entry, Target(21, "Amanita pantherina"))
        self.until(lambda: window.problems and self.settled(window))
        self.inat.refuse_posts = False
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        window._apply(entry, Target(21, "Amanita pantherina"))
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(500)[-1], ("Amanita pantherina", True))

    def test_a_failed_retry_keeps_track_of_an_unconfirmed_copy(self):
        window = self.start("inat", wait=False)
        create = self.mo.create_naming

        def then_down(*args, **kwargs):
            self.mo.down = self.mo.drop_answer = True
            return create(*args, **kwargs)

        self.mo.create_naming = then_down
        self.until(lambda: window.problems and self.settled(window))
        window._try_again()  # it can't even be read
        self.until(lambda: window.problems and self.settled(window))
        row = self.store.get("mo", LOGIN, 55)
        self.assertEqual(row.status, status.LINKED)
        self.assertTrue(row.write_ref["pending"]["created"])

    def test_a_different_fungus_there_is_left_alone(self):
        window = self.start("inat", vision(("Russula emetica", 0.9)))
        self.assertEqual((self.inat.writes, self.mo.writes), ([], []))
        self.assertEqual(window.current.status, status.NEEDS_REVIEW)
        window._approve()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        self.assertEqual(self.mo.writes, [])
        # Unless the user says so.
        window._show(window.entries[500])
        window._identify_linked()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.mo_names(), ["Amanita muscaria"])

    def test_a_name_the_other_site_lacks(self):
        window = self.start("inat", names=self.NAMES[1:])
        self.assertEqual(self.inat.mine(500), [("Amanita muscaria", True)])
        self.assertEqual(self.mo.writes, [])
        self.assertIn("isn't on Mushroom Observer", window._linked_text(window.entries[500]))
        self.assertIsNone(self.store.get("mo", LOGIN, 55))

    def test_correcting_to_a_name_the_other_site_lacks_removes_the_wrong_one(self):
        window = self.start("inat", names=self.NAMES[:1])
        window._apply(window.entries[500], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.mo_names(), [])

    def test_the_copy_is_remembered_and_can_still_be_corrected(self):
        self.start("inat").close()
        inat = INatSite(self.inat, LOGIN, lambda: "jwt")
        mo = MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank())
        again = self.build("inat", inat, self.seen, other=mo)
        again.namer = MONamer(self.mo, 7, "key")
        self.assertTrue(again.entries[500].mirror.is_posted)
        self.until(lambda: self.settled(again))
        again._item_clicked(again.items[500])
        self.until(lambda: again.current is again.entries[500])
        again._apply(again.entries[500], WRONG)
        self.until(lambda: self.settled(again))
        self.assertEqual(self.mo_names(), ["Amanita pantherina"])


if __name__ == "__main__":
    unittest.main()
