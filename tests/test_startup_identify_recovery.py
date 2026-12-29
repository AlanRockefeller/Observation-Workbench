import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QObject, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMainWindow

from observation_workbench.ui import main_window
from observation_workbench.ui.main_window import MainWindow

ME = "alan_rockefeller"


class FakeManager(QObject):
    verification_completed = Signal(int, object)

    def __init__(self, rows):
        super().__init__()
        self.rows = rows
        self.verified = []
        self.resume_queued_actions = Mock()
        self.request_dispatch_actions_with_results = Mock(return_value=((), ()))
        self.retryable_authentication_failure_count = Mock(return_value=0)

    def list_actions(self):
        return self.rows

    def verify_again(self, action_id):
        self.verified.append(action_id)
        return True


class FakeWindow(QMainWindow):
    def __init__(self, rows, signed_in=True):
        super().__init__()
        self._closing = False
        self._startup_recovery_prompt_shown = False
        self._auth_state = SimpleNamespace(
            is_authenticated=signed_in, is_expired=False, login=ME if signed_in else ""
        )
        self._identify_actions = FakeManager(rows)
        self._show_startup_identify_recovery_prompt = Mock()


def row(action_id, state, parent=None):
    return {
        "local_action_id": action_id,
        "account_login": ME,
        "observation_id": 1,
        "action_type": "reviewed",
        "desired_state": 1,
        "state": state,
        "parent_action_id": parent,
    }


def start(window, then):
    MainWindow._start_startup_identify_recovery(window, then)


class StartupRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_checks_uncertain_rows_one_at_a_time_then_prompts_without_sending(self):
        window = FakeWindow(
            [row(1, "ambiguous"), row(2, "queued", parent=1), row(3, "submitted_unverified")]
        )
        then = Mock()
        start(window, then)
        manager = window._identify_actions
        self.assertEqual(manager.verified, [1])
        window._show_startup_identify_recovery_prompt.assert_not_called()
        manager.verification_completed.emit(1, None)
        self.assertEqual(manager.verified, [1, 3])
        manager.verification_completed.emit(3, None)
        window._show_startup_identify_recovery_prompt.assert_called_once_with((1, 3))
        then.assert_called_once()
        manager.resume_queued_actions.assert_not_called()
        # A late signal after finishing changes nothing.
        manager.verification_completed.emit(3, None)
        then.assert_called_once()

    def test_stalled_check_still_shows_the_notice(self):
        window = FakeWindow([row(1, "ambiguous")])
        then = Mock()
        with patch.object(main_window, "_STARTUP_RECOVERY_CHECK_TIMEOUT_MS", 10):
            start(window, then)
            loop = QEventLoop()
            QTimer.singleShot(100, loop.quit)
            loop.exec()
        window._show_startup_identify_recovery_prompt.assert_called_once_with((1,))
        then.assert_called_once()

    def test_send_now_authorizes_only_the_rows_the_message_counted(self):
        window = FakeWindow(
            [
                row(1, "ambiguous"),
                row(2, "queued", parent=1),
                row(3, "queued", parent=1),
                row(4, "queued"),
            ]
        )
        with patch.object(main_window, "QMessageBox") as box_class:
            box = box_class.return_value
            buttons = {}
            box.addButton.side_effect = lambda text, _role: buttons.setdefault(
                text, object()
            )
            box.clickedButton.side_effect = lambda: buttons["Send 2 now"]
            MainWindow._show_startup_identify_recovery_prompt(window)
            box_class.information.assert_not_called()
        manager = window._identify_actions
        manager.request_dispatch_actions_with_results.assert_called_once_with((2, 4))
        manager.resume_queued_actions.assert_not_called()

    def test_signed_out_or_nothing_uncertain_prompts_straight_away(self):
        window = FakeWindow([row(1, "ambiguous")], signed_in=False)
        then = Mock()
        start(window, then)
        self.assertEqual(window._identify_actions.verified, [])
        window._show_startup_identify_recovery_prompt.assert_called_once_with(())
        then.assert_called_once()


if __name__ == "__main__":
    unittest.main()
