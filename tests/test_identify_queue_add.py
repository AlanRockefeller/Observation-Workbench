import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray
from PySide6.QtWidgets import QApplication, QPushButton

from observation_workbench.models import StudyObservation
from observation_workbench.services.identify_session import (
    IdentifyQueryPlan,
    IdentifySession,
    IdentifySessionItem,
)
from observation_workbench.ui import identify_window
from observation_workbench.ui.identify_setup_dialog import _parse_queue_input


class IdentifyAppendQueueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_accepts_single_id_ordered_pasted_list_and_search_url(self):
        self.assertEqual(_parse_queue_input("123").params, [("id", "123")])
        self.assertEqual(
            _parse_queue_input(
                "34, https://www.inaturalist.org/observations/12\n56 34"
            ).params,
            [("id", "34,12,56")],
        )
        self.assertEqual(
            _parse_queue_input(
                "https://www.inaturalist.org/observations?id=56,34"
            ).params,
            [("id", "56,34")],
        )
        self.assertIsNone(_parse_queue_input("12, unknown"))
        self.assertEqual(
            _parse_queue_input(
                "34,https://www.inaturalist.org/observations/12,56"
            ).params,
            [("id", "34,12,56")],
        )
        # A comma inside a URL's query is not another pasted observation.
        self.assertNotIn(
            ("id", "12,34"),
            _parse_queue_input(
                "https://www.inaturalist.org/observations/12?taxon_id=56,34"
            ).params,
        )

    def test_add_button_appends_and_skips_duplicate_and_pending_observations(self):
        def item(observation_id):
            return IdentifySessionItem(
                observation_id, StudyObservation(observation_id, "observer")
            )

        plan = IdentifyQueryPlan((), (), prefetch_radius=0)
        session = IdentifySession(plan, [item(1), item(2)])
        additions = IdentifySession(plan, [item(2), item(3), item(5), item(4), item(5)])
        settings = Mock(
            cache_dir=Path("/tmp"),
            memory_cache_max_mb=1,
            identify_window_geometry=QByteArray(),
            identify_window_state=QByteArray(),
            identify_splitter_state=QByteArray(),
            identify_active_tab=0,
        )
        with (
            patch.object(identify_window, "shared_local_taxonomy"),
            patch.object(identify_window, "IdentifySetupDialog") as setup,
        ):
            window = identify_window.IdentifyWindow(
                session, settings, Mock(), Mock(), str
            )
            self.addCleanup(window.close)
            window.move_observation(1)
            window._vision_pending_items[3] = item(3)
            with patch.object(
                window._prefetch,
                "append_observations",
                wraps=window._prefetch.append_observations,
            ) as append:
                dialog = setup.return_value
                dialog.exec.side_effect = (
                    lambda: dialog.session_ready.connect.call_args.args[0](additions)
                )
                button = next(
                    button
                    for button in window.findChildren(QPushButton)
                    if button.text() == "Add observations…"
                )
                button.click()
                self.assertTrue(setup.call_args.kwargs["append_to_queue"])
                self.assertEqual(
                    [obs.obs_id for obs in append.call_args.args[0]], [5, 4]
                )

            self.assertEqual([obs.obs_id for obs in session.observations], [1, 2, 5, 4])
            self.assertEqual(window._current_observation().obs_id, 2)
            self.assertIn(5, window._detail_states)
            self.assertEqual(
                window.statusBar().currentMessage(),
                "Added 2 observations to the queue.",
            )
            window.move_observation(1)
            self.assertEqual(window._current_observation().obs_id, 5)
