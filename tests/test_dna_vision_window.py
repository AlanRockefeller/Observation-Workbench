"""DNA + Vision ID end to end: the real window, engine, store and Identify journal
against stand-ins for the sites."""

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from dna_vision_fakes import (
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
    observation,
    vision,
)
from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QMessageBox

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

    def build(self, source, site, seen, answer=None, *, count=5, cutoff=85, login=LOGIN, other=None):
        engine = DNAVisionEngine(
            site, self.store, lambda: "token", other=other, vision=seen, lookup=lambda b, x: dict(answer or dna())
        )
        window = ui.DNAVisionWindow(
            DNAVisionConfig(
                source, cutoff, count, mo_login=LOGIN, mo_api_key="key" if other else ""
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
        self.assertEqual({w[1] for w in self.inat.writes}, {4, 3})
        self.assertEqual(self.seen.asked, [4, 3])

    def test_the_cutoff_holds_back(self):
        window = self.start({1: GOOD}, observation(1, its(1)), cutoff=99)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.writes, [])
        window._approve()
        self.until(lambda: self.settled(window))
        self.assertEqual(self.store.get("inat", LOGIN, 1).status, status.APPROVED)
        self.assertEqual(self.inat.mine(1), [("Amanita muscaria", True)])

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

    def test_an_id_over_a_day_old_is_superseded(self):
        window = self.start({1: GOOD}, observation(1, its(1)))
        self.until(lambda: self.settled(window))
        window.entries[1].posted_at -= 25 * 3600
        window._apply(window.entries[1], WRONG)
        self.until(lambda: self.settled(window))
        self.assertEqual(self.inat.mine(1), [("Amanita muscaria", False), ("Amanita pantherina", True)])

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
        window._item_clicked(window.items[5])
        done = window.auto_done
        self.until(lambda: not window.working)
        for _ in range(20):
            self.app.processEvents()
        self.assertEqual((window.auto_done, window.current.obs_id), (done, 5))
        self.assertIsNotNone(window.held)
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
        self.assertEqual(self.seen.asked, [2, 1, 3])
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


class LinkedWindowTests(WindowCase):
    """An ID and its copy on the other site stay in step."""

    NAMES = [mo_name(20, "Amanita muscaria"), mo_name(21, "Amanita pantherina")]

    def start(self, source, there=GOOD, *, names=None):
        self.inat = FakeINat(link_to_mo(observation(500, its(1)), 55))
        self.mo = FakeMO(
            mo_observation(55, [{"id": 1, "bases": its(1)}], external_links=link_to_inat(500)),
            names=self.NAMES if names is None else names,
        )
        self.manager = IdentifyActionManager(
            self.inat, self.db, lambda: SimpleNamespace(api_token="jwt", login=LOGIN)
        )
        inat = INatSite(self.inat, LOGIN, lambda: "jwt")
        mo = MOSite(self.mo, LOGIN, 7, store=self.store, genbank=FakeGenBank())
        on_inat = source == "inat"
        self.seen = FakeVision({500: GOOD if on_inat else there, 55: there if on_inat else GOOD})
        window = self.build(source, *((inat,) if on_inat else (mo,)), self.seen, other=mo if on_inat else inat)
        window.namer = MONamer(self.mo, 7, "key")
        self.until(lambda: self.settled(window))
        return window

    def settled(self, window):
        everything = [*window.entries.values(), *window.mirrors.values()]
        return not window.automatic and not window._jobs and not any(e.busy for e in everything)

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
