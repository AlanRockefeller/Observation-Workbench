import json
import os
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray
from PySide6.QtWidgets import QApplication

from observation_workbench.models import (
    StudyComment,
    StudyIdentification,
    StudyObservation,
    StudyTaxon,
)
from observation_workbench.services.action_plan import ActionPlan, PlannedAction
from observation_workbench.services.identify_actions import IdentifyAuthSnapshot
from observation_workbench.services.identify_session import (
    IdentifyQueryPlan,
    IdentifySession,
    IdentifySessionItem,
)
from observation_workbench.ui import identify_window

ME = "alan_rockefeller"
DECASTES = StudyTaxon(3, "Lyophyllum decastes", rank="species", ancestry="47160/1/2")
ELEPHANTINUM = StudyTaxon(
    4, "Lyophyllum elephantinum", rank="species", ancestry="47160/1/2"
)


def obs(obs_id, *idents, grade="needs_id", taxon=DECASTES, comments=()):
    return StudyObservation(
        obs_id,
        "observer",
        uuid=f"00000000-0000-4000-8000-{obs_id:012d}",
        taxon=taxon,
        quality_grade=grade,
        all_identifications=list(idents),
        comments=list(comments),
    )


def journal(action_id, state, *, action_type="identification", login=ME, **payload):
    return {
        "local_action_id": action_id,
        "observation_id": 1,
        "action_type": action_type,
        "state": state,
        "account_login": login,
        "payload_json": json.dumps(payload),
    }


def ident(user, taxon):
    return StudyIdentification(ident_id=len(user), taxon=taxon, user_login=user)


class IdentifyActionPlanModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_window(self, observations, actions):
        plan = ActionPlan("lyophyllum", tuple(actions), taxa={4: ELEPHANTINUM})
        session = IdentifySession(
            IdentifyQueryPlan((), (), prefetch_radius=0),
            [IdentifySessionItem(o.obs_id, o) for o in observations],
            action_plan=plan,
        )
        settings = Mock(
            cache_dir=Path("/tmp"),
            memory_cache_max_mb=1,
            identify_window_geometry=QByteArray(),
            identify_window_state=QByteArray(),
            identify_splitter_state=QByteArray(),
            identify_active_tab=0,
            identify_advance_after_identification=True,
        )
        manager = Mock()
        manager.current_authentication.return_value = IdentifyAuthSnapshot(
            login=ME, authenticated=True
        )
        manager.list_actions.return_value = []
        manager.actions_for_observation.return_value = []
        manager.request_dispatch.return_value = True
        patches = [
            patch.object(identify_window, "shared_local_taxonomy"),
            patch.object(identify_window.IdentifyWindow, "_load_nearby_details"),
            patch.object(identify_window.IdentifyWindow, "_start_detail_request"),
            patch.object(identify_window.IdentifyWindow, "_start_current_user_lookup"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        window = identify_window.IdentifyWindow(
            session, settings, Mock(), Mock(), str, action_manager=manager
        )
        self.addCleanup(window.close)
        return window

    def mark_fresh(self, window, obs_id, *, age=0.0):
        window._detail_states[obs_id].status = "complete"
        window._detail_loaded_at[obs_id] = time.monotonic() - age
        window._update_plan_banner()

    def test_waits_for_fresh_details_then_prefills_add_id_without_posting(self):
        row = PlannedAction(
            1,
            taxon_id=4,
            taxon_name="Lyophyllum elephantinum",
            comment="Per the paper.",
            tag_others=True,
            note="sequenced",
        )
        window = self.make_window([obs(1, ident("fan", DECASTES))], [row])
        banner = window._plan_banner
        self.assertIn("Loading this observation", banner.state_text())
        self.assertTrue(banner.apply_enabled)

        # P without fresh details refreshes first and remembers to open after.
        with patch.object(window, "_refresh_current_observation") as refresh:
            window._apply_planned_action()
        refresh.assert_called_once()
        self.assertEqual(window._plan_open_after_refresh, 1)
        self.assertIsNone(window._add_id_dialog)

        self.mark_fresh(window, 1)
        self.assertIn("Ready", banner.state_text())
        self.assertIn("Explicit disagreement: no", banner.state_text())
        self.assertEqual(banner.body_text(), "Per the paper.\n\n@fan")
        self.assertIn("Nobody else has identified this", banner.warnings_text())

        with patch(
            "observation_workbench.ui.taxon_autocomplete.TaxonAutocompleteField._start_search"
        ) as search:
            window._apply_planned_action()
        dialog = window._add_id_dialog
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.close)
        search.assert_not_called()  # selected by ID, never by a name search
        self.assertEqual(dialog._taxon_field.selected_item.taxon_id, 4)
        self.assertEqual(dialog._body_edit.toPlainText(), "Per the paper.\n\n@fan")
        self.assertFalse(dialog._disagree_check.isChecked())
        # Opening the dialog journals nothing; only Submit would.
        window._action_manager.queue_identification.assert_not_called()

        # Simulate Submit having journaled the action: the row is recorded and
        # the window advances (single-row plan: stays at the last item).
        window._add_id_journaled(77, 1, ELEPHANTINUM)
        self.assertEqual(window._plan_submitted, {1: 77})
        self.assertIn("Submitted as local action #77", banner.state_text())
        self.assertFalse(banner.apply_enabled)

    def test_stale_details_are_refreshed_and_pending_open_cleared_on_navigation(self):
        rows = [
            PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
            PlannedAction(2, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
        ]
        window = self.make_window([obs(1), obs(2)], rows)
        self.mark_fresh(window, 1, age=identify_window.PLAN_DETAIL_MAX_AGE_SECONDS + 5)
        with patch.object(window, "_refresh_current_observation") as refresh:
            window._apply_planned_action()
        refresh.assert_called_once()
        self.assertIsNone(window._add_id_dialog)
        window.move_observation(1)
        self.assertIsNone(window._plan_open_after_refresh)

    def test_failed_read_cancels_the_pending_open(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        window = self.make_window([obs(1)], rows)
        with patch.object(window, "_refresh_current_observation"):
            window._apply_planned_action()
        self.assertEqual(window._plan_open_after_refresh, 1)
        request = Mock(requested_ids=(1,), operation="details", explicit=False)
        request.version_for.return_value = window._observation_refresh_versions.get(
            1, 0
        )
        with patch.object(window, "_is_current_detail_request", return_value=True):
            window._details_failed(request, RuntimeError("offline"))
        self.assertIsNone(window._plan_open_after_refresh)
        self.assertIn("Couldn't load", window._plan_banner.state_text())

    def test_unresolved_journal_row_from_earlier_session_counts_as_submitted(self):
        rows = [PlannedAction(1, action="comment", comment="Please update.")]
        window = self.make_window([obs(1)], rows)
        window._action_manager.actions_for_observation.return_value = [
            {
                "local_action_id": 41,
                "action_type": "comment",
                "state": "submitted_unverified",
                "account_login": ME.upper(),
                "payload_json": json.dumps({"body": "Please update.\n\n@fan"}),
            }
        ]
        self.mark_fresh(window, 1)
        self.assertIn("local action #41", window._plan_banner.state_text())
        self.assertFalse(window._plan_banner.apply_enabled)
        window._apply_planned_action()
        self.assertIsNone(window._comment_dialog)

    def test_p_waits_for_an_in_flight_read_instead_of_queueing_another(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        window = self.make_window([obs(1)], rows)
        window._detail_states[1].status = "in_flight"
        with patch.object(window, "_refresh_current_observation") as refresh:
            window._apply_planned_action()
        refresh.assert_not_called()
        self.assertEqual(window._plan_open_after_refresh, 1)

    def test_lookahead_batches_reads_for_rows_ahead(self):
        observations = [obs(i) for i in range(1, 15)]
        rows = [
            PlannedAction(i, taxon_id=4, taxon_name="Lyophyllum elephantinum")
            for i in range(1, 15)
        ]
        window = self.make_window(observations, rows)
        start = window._start_detail_request
        # Opening the window asks for the current row and the next ten at once.
        first = start.call_args_list[0]
        self.assertEqual(first.args[0], list(range(1, 12)))
        for i in range(1, 12):
            self.mark_fresh(window, i)
        start.reset_mock()
        # One new row entering the window is not worth its own request...
        window.move_observation(1)
        start.assert_not_called()
        # ...but stale rows just ahead are re-read together before arrival.
        for i in range(2, 8):
            self.mark_fresh(
                window, i, age=identify_window.PLAN_DETAIL_MAX_AGE_SECONDS
            )
        window._load_plan_lookahead()
        self.assertEqual(start.call_args.args[0], [2, 3, 4, 5, 6, 7, 12])

    def test_plan_sessions_prefetch_photos_further_ahead(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        window = self.make_window([obs(1)], rows)
        self.assertEqual(
            window._photo_prefetch_radius(), identify_window.PLAN_MIN_PHOTO_RADIUS
        )

    def test_done_rows_offer_nothing_to_post(self):
        rows = [
            PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
            PlannedAction(2, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
        ]
        window = self.make_window(
            [
                obs(1, taxon=ELEPHANTINUM, grade="research"),
                obs(2, ident(ME, ELEPHANTINUM)),
            ],
            rows,
        )
        self.mark_fresh(window, 1)
        self.assertIn("Already Research Grade", window._plan_banner.state_text())
        self.assertFalse(window._plan_banner.apply_enabled)
        window._apply_planned_action()
        self.assertIsNone(window._add_id_dialog)
        window.move_observation(1)
        self.mark_fresh(window, 2)
        self.assertIn(
            "already Lyophyllum elephantinum", window._plan_banner.state_text()
        )

    def test_comment_rows_prefill_comment_and_advance_after_journaling(self):
        rows = [
            PlannedAction(
                1,
                action="comment",
                taxon_id=4,
                comment="Please update.",
                tag_others=True,
            ),
            PlannedAction(2, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
        ]
        window = self.make_window(
            [obs(1, ident(ME, ELEPHANTINUM), ident("fan", DECASTES)), obs(2)], rows
        )
        self.mark_fresh(window, 1)
        window._apply_planned_action()
        dialog = window._comment_dialog
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog._body_edit.toPlainText(), "Please update.\n\n@fan")
        window._comment_journaled(88, 1)
        self.assertEqual(window._plan_submitted, {1: 88})
        self.assertEqual(window._current_observation().obs_id, 2)

    def test_manual_comment_does_not_count_as_plan_or_navigate(self):
        rows = [PlannedAction(1, action="comment", taxon_id=4, comment="Hi there.")]
        window = self.make_window([obs(1), obs(2)], rows)
        window._comment_journaled(5, 1)
        self.assertEqual(window._plan_submitted, {})
        self.assertEqual(window._current_observation().obs_id, 1)

    def submitted_window(self, *observations):
        """A window whose first row was submitted from the plan as action 77."""
        observations = observations or (obs(1, ident("fan", DECASTES)),)
        window = self.make_window(
            observations,
            [
                PlannedAction(
                    o.obs_id, taxon_id=4, taxon_name="Lyophyllum elephantinum"
                )
                for o in observations
            ],
        )
        window._settings.identify_advance_after_identification = False
        self.mark_fresh(window, 1)
        window._plan_dialog_observation = 1
        window._add_id_journaled(77, 1, ELEPHANTINUM)
        self.assertIn("#77", window._plan_banner.state_text())
        return window

    def set_journal(self, window, *rows):
        window._action_manager.actions_for_observation.return_value = list(rows)

    def test_reviewed_rows_with_work_left_are_not_skipped(self):
        comment = dict(
            action="comment", taxon_id=4, comment="Please update.", tag_others=True
        )
        mine = ident(ME, ELEPHANTINUM)
        window = self.make_window(
            [
                obs(1),
                obs(2, mine, ident("fan", DECASTES)),  # follow-up still to post
                obs(3, mine),  # nobody left to tag
                obs(4),  # reviewed, not in the plan
                obs(5),  # reviewed without an ID
            ],
            [
                PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
                PlannedAction(2, **comment),
                PlannedAction(3, **comment),
                PlannedAction(5, taxon_id=4, taxon_name="Lyophyllum elephantinum"),
            ],
        )
        window._is_observation_reviewed = lambda o: o.obs_id != 1
        window._current_user_id_resolved(9)
        seen = [window._current_observation().obs_id]
        for _ in range(4):
            window.move_observation(1)
            seen.append(window._current_observation().obs_id)
        self.assertEqual(seen, [1, 2, 5, 5, 5])
        # R on a planned row still skips it.
        window._local_reviewed_action_observations[50] = 2
        window._local_reviewed_action_states[50] = "queued"
        window.move_observation(-1)
        self.assertEqual(window._current_observation().obs_id, 1)

    def test_header_does_not_claim_the_queue_is_done_while_rows_remain(self):
        window = self.make_window(
            [obs(1, ident("a", DECASTES)), obs(2, ident("b", DECASTES))],
            [
                PlannedAction(1, "identify", 4, "Lyophyllum elephantinum"),
                PlannedAction(2, "identify", 4, "Lyophyllum elephantinum"),
            ],
        )
        window._is_observation_reviewed = lambda _o: True
        window._plan_submitted[1] = 10
        window._action_manager.actions_for_observation.side_effect = lambda i: (
            [journal(10, "queued", taxon_id=4)] if i == 1 else []
        )
        window._update_header()
        self.assertIn("already reviewed", window._header.text())
        self.assertNotIn("no unreviewed observations left", window._header.text())
        window._plan_submitted[2] = 11
        window._action_manager.actions_for_observation.side_effect = lambda i: [
            journal(9 + i, "queued", taxon_id=4)
        ]
        window._update_header()
        self.assertIn("no unreviewed observations left", window._header.text())

    def test_rejected_or_cancelled_row_can_be_posted_again(self):
        for state in ("failed_terminal", "cancelled"):
            with self.subTest(state):
                window = self.submitted_window()
                row = journal(77, state, taxon_id=4)
                self.set_journal(window, row)
                window._action_manager_changed(row)
                self.assertEqual(window._plan_submitted, {})
                self.assertIn("Ready", window._plan_banner.state_text())
                self.assertTrue(window._plan_banner.apply_enabled)

    def test_retryable_failure_still_counts_as_submitted(self):
        window = self.submitted_window()
        row = journal(77, "failed_retryable", taxon_id=4)
        self.set_journal(window, row)
        window._action_manager_changed(row)
        self.assertIn("#77", window._plan_banner.state_text())
        self.assertFalse(window._plan_banner.apply_enabled)

    def test_stopped_tracking_rereads_before_offering_the_row_again(self):
        window = self.submitted_window()
        row = journal(77, "tracking_cancelled", taxon_id=4)
        self.set_journal(window, row)
        window._start_detail_request.reset_mock()
        window._action_manager_changed(row)
        self.assertEqual(window._start_detail_request.call_args.args[0], [1])
        self.assertNotIn("Ready", window._plan_banner.state_text())

    def test_stopped_tracking_ignores_a_read_that_began_before_the_write(self):
        window = self.submitted_window()
        window._detail_states[1].status = "in_flight"
        version = window._observation_refresh_versions.get(1, 0)
        row = journal(77, "tracking_cancelled", taxon_id=4)
        self.set_journal(window, row)
        window._action_manager_changed(row)
        self.assertGreater(window._observation_refresh_versions[1], version)
        self.assertEqual(window._detail_states[1].status, "not_requested")

    def test_stopped_tracking_rereads_a_row_submitted_in_an_earlier_session(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        for change, reread in (
            (journal(5, "tracking_cancelled", taxon_id=4), True),
            (journal(5, "tracking_cancelled", taxon_id=3), False),
            (journal(5, "tracking_cancelled", login="other", taxon_id=4), False),
        ):
            with self.subTest(change["payload_json"], login=change["account_login"]):
                window = self.make_window([obs(1, ident("fan", DECASTES))], rows)
                self.set_journal(window, change)
                self.mark_fresh(window, 1)
                window._start_detail_request.reset_mock()
                window._action_manager_changed(change)
                self.assertEqual(window._start_detail_request.called, reread)
                self.assertEqual(
                    "Ready" in window._plan_banner.state_text(), not reread
                )

    def test_another_accounts_submission_does_not_block_this_one(self):
        window = self.submitted_window()
        self.set_journal(window, journal(77, "confirmed", taxon_id=4))
        window._action_manager.current_authentication.return_value = (
            IdentifyAuthSnapshot(login="second_account", authenticated=True)
        )
        window._action_manager_authentication_changed()
        self.assertIn("Ready", window._plan_banner.state_text())

    def test_unrelated_local_actions_do_not_count_as_the_plan_row(self):
        identify = PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")
        comment = PlannedAction(1, action="comment", comment="Please update.")
        for planned, unrelated, same in (
            (
                identify,
                journal(5, "ambiguous", taxon_id=3),
                journal(6, "ambiguous", taxon_id=4),
            ),
            (
                comment,
                journal(5, "failed_retryable", action_type="comment", body="Nice!"),
                journal(
                    6, "ambiguous", action_type="comment", body="Please  update. @fan"
                ),
            ),
        ):
            with self.subTest(planned.action):
                window = self.make_window([obs(1)], [planned])
                self.set_journal(window, unrelated)
                self.mark_fresh(window, 1)
                self.assertIn("Ready", window._plan_banner.state_text())
                self.set_journal(window, unrelated, same)
                window._update_plan_banner()
                self.assertIn("#6", window._plan_banner.state_text())

    def test_missing_observation_cancels_the_pending_open(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        window = self.make_window([obs(1)], rows)
        with patch.object(window, "_refresh_current_observation"):
            window._apply_planned_action()
        request = Mock(requested_ids=frozenset({1}), started_at=0.0)
        request.version_for.return_value = window._observation_refresh_versions[1]
        with patch.object(window, "_is_current_detail_request", return_value=True):
            window._details_loaded(request, {"results": []})
        self.assertIsNone(window._plan_open_after_refresh)
        self.assertIn("didn't return", window._plan_banner.state_text())
        self.assertTrue(window._plan_banner.apply_enabled)

    def test_confirmed_refresh_updates_the_banner_and_answers_a_waiting_p(self):
        window = self.submitted_window()
        window._detail_loaded_at[1] = 0.0
        window.apply_confirmed_observation_refresh(obs(1, ident(ME, ELEPHANTINUM)))
        self.assertIn(
            "already Lyophyllum elephantinum", window._plan_banner.state_text()
        )
        self.assertGreater(window._detail_loaded_at[1], 0.0)
        # The refresh discards any read in flight, so it must answer P itself.
        window._plan_open_after_refresh = 1
        window.apply_confirmed_observation_refresh(obs(1, ident(ME, ELEPHANTINUM)))
        self.assertIsNone(window._plan_open_after_refresh)

    def test_banner_follows_sign_out_and_sign_in(self):
        rows = [PlannedAction(1, taxon_id=4, taxon_name="Lyophyllum elephantinum")]
        window = self.make_window([obs(1)], rows)
        self.mark_fresh(window, 1)
        window._plan_open_after_refresh = 1
        auth = window._action_manager.current_authentication
        auth.return_value = IdentifyAuthSnapshot(login="", authenticated=False)
        window._action_manager_authentication_changed()
        self.assertIn("Sign in", window._plan_banner.state_text())
        self.assertFalse(window._plan_banner.apply_enabled)
        self.assertIsNone(window._plan_open_after_refresh)
        auth.return_value = IdentifyAuthSnapshot(login=ME, authenticated=True)
        window._action_manager_authentication_changed()
        self.assertIn("Ready", window._plan_banner.state_text())
        self.assertTrue(window._plan_banner.apply_enabled)

    def test_already_posted_comment_and_unplanned_observation(self):
        rows = [PlannedAction(1, action="comment", comment="Hi there.")]
        window = self.make_window(
            [obs(1, comments=[StudyComment(9, ME, "Hi there.")]), obs(2)], rows
        )
        self.mark_fresh(window, 1)
        self.assertIn("already posted this comment", window._plan_banner.state_text())
        window.move_observation(1)
        self.assertIn("not in the plan", window._plan_banner.state_text())


if __name__ == "__main__":
    unittest.main()
