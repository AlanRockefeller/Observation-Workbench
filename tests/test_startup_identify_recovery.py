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
    _send_recovery_notice_actions = MainWindow._send_recovery_notice_actions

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

    def click_send(self, window, label, while_open=lambda: None):
        """Show the notice, let ``while_open`` happen, then press ``label``."""
        with patch.object(main_window, "QMessageBox") as box_class:
            box = box_class.return_value
            buttons = {}
            box.addButton.side_effect = lambda text, _role: buttons.setdefault(
                text, object()
            )
            box.exec.side_effect = while_open
            box.clickedButton.side_effect = lambda: buttons[label]
            MainWindow._show_startup_identify_recovery_prompt(window)
        return box_class

    def test_send_now_authorizes_only_the_rows_the_message_counted(self):
        window = FakeWindow(
            [
                row(1, "ambiguous"),
                row(2, "queued", parent=1),
                row(3, "queued", parent=1),
                row(4, "queued"),
            ]
        )
        box_class = self.click_send(window, "Send 2 now")
        box_class.information.assert_not_called()
        manager = window._identify_actions
        manager.request_dispatch_actions_with_results.assert_called_once_with((2, 4))
        manager.resume_queued_actions.assert_not_called()

    def test_send_now_skips_a_write_confirmed_while_the_notice_was_open(self):
        window = FakeWindow(
            [
                row(1, "ambiguous"),
                row(2, "ambiguous", parent=1),
                row(3, "queued", parent=1),
                row(4, "queued"),
            ]
        )
        manager = window._identify_actions

        def confirm_sibling():
            manager.rows[1] = row(2, "confirmed", parent=1)

        box_class = self.click_send(window, "Send 2 now", confirm_sibling)
        manager.request_dispatch_actions_with_results.assert_called_once_with((4,))
        self.assertIn("1 of 2", box_class.information.call_args.args[2])

    def test_signed_out_or_nothing_uncertain_prompts_straight_away(self):
        window = FakeWindow([row(1, "ambiguous")], signed_in=False)
        then = Mock()
        start(window, then)
        self.assertEqual(window._identify_actions.verified, [])
        window._show_startup_identify_recovery_prompt.assert_called_once_with(())
        then.assert_called_once()


class ConfirmedRefreshRestartTests(unittest.TestCase):
    RECORD = {"results": [{"id": 1, "user": {"login": "x"}}]}

    def make_window(self):
        """A stand-in main window, the reads it starts, and its Identify window."""
        started = []
        window = SimpleNamespace(
            _closing=False,
            _identify_refresh_auth_generation=0,
            _identify_refresh_in_flight={},
            _identify_refresh_pending={},
            _identify_refresh_live_signals=set(),
            _identify_refresh_warnings={},
            _identify_windows={Mock()},
            _client=Mock(),
            _auth_state=SimpleNamespace(api_token="token"),
            _pool=SimpleNamespace(start=started.append),
            _replace_observation=Mock(),
            _update_identify_actions_ui=Mock(),
        )
        for name in (
            "_request_confirmed_observation_refresh",
            "_start_confirmed_observation_refresh",
            "_restart_confirmed_observation_refresh",
            "_confirmed_observation_refresh_loaded",
            "_complete_confirmed_observation_refresh",
            "_record_confirmed_refresh_warning",
            "_identify_actions_changed",
        ):
            setattr(window, name, getattr(MainWindow, name).__get__(window))
        (identify,) = window._identify_windows
        return window, started, identify

    def test_read_that_began_before_tracking_stopped_is_ignored(self):
        window, started, identify = self.make_window()
        window._request_confirmed_observation_refresh(1, "")
        window._identify_actions_changed(row(9, "confirmed"))
        self.assertEqual(len(started), 1)
        window._identify_actions_changed(row(9, "tracking_cancelled"))
        self.assertEqual(len(started), 2)
        started[0].signals.loaded.emit(self.RECORD)
        identify.apply_confirmed_observation_refresh.assert_not_called()
        started[1].signals.loaded.emit(self.RECORD)
        identify.apply_confirmed_observation_refresh.assert_called_once()
        self.assertEqual(window._identify_refresh_in_flight, {})
        # Nothing in flight: stopping tracking starts no read of its own.
        window._identify_actions_changed(row(9, "tracking_cancelled"))
        self.assertEqual(len(started), 2)

    def test_late_read_does_not_pass_for_a_newer_one_of_the_same_observation(self):
        window, started, identify = self.make_window()
        window._request_confirmed_observation_refresh(1, "")
        window._identify_actions_changed(row(9, "tracking_cancelled"))
        started[1].signals.loaded.emit(self.RECORD)
        identify.apply_confirmed_observation_refresh.assert_called_once()
        # A later confirmation reads again; only now does the first read return.
        window._request_confirmed_observation_refresh(1, "")
        started[0].signals.loaded.emit(self.RECORD)
        identify.apply_confirmed_observation_refresh.assert_called_once()
        started[2].signals.loaded.emit(self.RECORD)
        self.assertEqual(identify.apply_confirmed_observation_refresh.call_count, 2)


if __name__ == "__main__":
    unittest.main()
