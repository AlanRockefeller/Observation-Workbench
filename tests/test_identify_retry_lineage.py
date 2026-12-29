"""Confirming one attempt at a write must stop every other queued attempt."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PySide6.QtCore import QCoreApplication

from observation_workbench.services import identify_actions
from observation_workbench.services.identify_actions import (
    ActionOutcome,
    ActionPhase,
    IdentifyActionManager,
    VerificationResult,
    VerificationStatus,
    WorkerResult,
)
from observation_workbench.storage.cache_db import CacheDB


class RetryLineageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._app = QCoreApplication.instance() or QCoreApplication([])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self._db = CacheDB(Path(tmp.name) / "metadata.db")
        self._client = mock.Mock()
        self._manager = IdentifyActionManager(
            self._client,
            self._db,
            lambda: SimpleNamespace(api_token="token", login="me"),
        )
        # Workers are recorded, never run, so nothing can reach the network.
        self._pool = mock.Mock()
        patcher = mock.patch.object(identify_actions, "QThreadPool")
        patcher.start().globalInstance.return_value = self._pool
        self.addCleanup(patcher.stop)

    def _queue_comment(self, observation_id: int = 1) -> int:
        return self._manager.queue_comment(
            account_login="me",
            observation_id=observation_id,
            observation_uuid=f"00000000-0000-4000-8000-{observation_id:012d}",
            body="Please update.",
        ).action_id

    def _mark_ambiguous(self, action_id: int) -> None:
        self.assertTrue(
            self._db.transition_identify_action(
                action_id, ("queued",), "ambiguous", outcome_unknown=1
            )
        )

    def _retry(self, action_id: int) -> int:
        retry_id = self._manager.retry_anyway(action_id, True)
        self.assertIsNotNone(retry_id)
        return retry_id

    def _state(self, action_id: int) -> str:
        return self._db.get_identify_action(action_id)["state"]

    def _verification_confirms(self, action_id: int) -> None:
        (signals,) = self._manager._live_action_signals
        self._manager._finished(
            signals,
            WorkerResult(
                action_id,
                ActionPhase.VERIFICATION_READ,
                ActionOutcome.CONFIRMED,
                verification=VerificationResult(VerificationStatus.CONFIRMED),
                verify_only=True,
            ),
        )

    def test_late_confirmation_stops_an_authorized_sibling_retry(self) -> None:
        first = self._queue_comment()
        self._mark_ambiguous(first)
        second = self._retry(first)
        self._mark_ambiguous(second)
        sibling = self._retry(first)

        self.assertTrue(self._manager.verify_again(second))
        self.assertTrue(self._manager.request_dispatch(sibling))
        self.assertTrue(self._manager.is_dispatch_authorized(sibling))
        self.assertEqual(self._pool.start.call_count, 1)

        self._verification_confirms(second)

        self.assertEqual(self._state(second), "confirmed")
        self.assertEqual(self._state(sibling), "cancelled")
        self.assertFalse(self._manager.is_dispatch_authorized(sibling))
        # Only the verification read was ever started; the comment was not.
        self.assertEqual(self._pool.start.call_count, 1)
        self.assertEqual(self._client.mock_calls, [])

    def test_confirmation_cancels_the_whole_lineage_and_nothing_else(self) -> None:
        first = self._queue_comment()
        self._mark_ambiguous(first)
        second = self._retry(first)
        self._mark_ambiguous(second)
        child = self._retry(second)
        sibling = self._retry(first)
        self._mark_ambiguous(sibling)
        nephew = self._retry(sibling)
        unrelated = self._queue_comment(observation_id=2)

        result = self._db.confirm_identify_action(second, ("ambiguous",))

        self.assertTrue(result.confirmed)
        self.assertEqual(set(result.cancelled_retry_action_ids), {child, nephew})
        self.assertEqual(self._state(first), "ambiguous")
        self.assertEqual(self._state(sibling), "ambiguous")
        self.assertEqual(self._state(unrelated), "queued")


if __name__ == "__main__":
    unittest.main()
