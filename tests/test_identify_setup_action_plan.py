import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from observation_workbench.models import StudyObservation
from observation_workbench.services.action_plan import parse_action_plan
from observation_workbench.services.identify_session import (
    IdentifySession,
    IdentifySessionItem,
)
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui import identify_setup_dialog
from observation_workbench.ui.identify_setup_dialog import IdentifySetupDialog

PLAN = parse_action_plan(
    "observation_id,taxon_id,taxon_name,comment\n"
    "30,4,Lyophyllum elephantinum,Per the paper\n"
    "10,4,Lyophyllum elephantinum,Per the paper\n"
    "20,4,Lyophyllum elephantinum,Per the paper\n",
    name="lyo",
)


def temp_settings() -> AppSettings:
    tmp = tempfile.TemporaryDirectory()
    settings = AppSettings.__new__(AppSettings)
    settings._s = QSettings(
        str(Path(tmp.name) / "settings.ini"), QSettings.Format.IniFormat
    )
    settings._tmp = tmp  # keep the directory alive with the settings
    return settings


class IdentifySetupActionPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_dialog(self, client, token="token"):
        dialog = IdentifySetupDialog(temp_settings(), client, token, login="me")
        self.addCleanup(dialog.close)
        # Run reads inline instead of on the thread pool.
        dialog._start_read = lambda _op, read, success, failure: _run(
            read, success, failure
        )
        return dialog

    def test_validates_taxa_then_emits_a_plan_session_in_plan_order(self):
        client = Mock()
        client.get_taxa_by_ids.return_value = {
            "results": [
                {
                    "id": 4,
                    "name": "Lyophyllum elephantinum",
                    "is_active": True,
                    "rank": "species",
                    "ancestry": "1/2",
                }
            ]
        }
        loaded = []

        def fake_load(_client, query_plan, token, is_cancelled=None):
            loaded.append((query_plan, token))
            return IdentifySession(
                query_plan,
                [IdentifySessionItem(i, StudyObservation(i, "o")) for i in (30, 10)],
            )

        dialog = self.make_dialog(client)
        emitted = []
        dialog.session_ready.connect(emitted.append)
        with (
            patch.object(identify_setup_dialog, "load_identify_session", fake_load),
            patch.object(identify_setup_dialog.QMessageBox, "information") as info,
        ):
            dialog._start_action_plan_session(PLAN)

        client.get_taxa_by_ids.assert_called_once_with([4])
        query_plan, token = loaded[0]
        self.assertEqual(query_plan.params, (("id", "30,10,20"),))
        self.assertEqual(query_plan.session_limit, 3)
        self.assertEqual(token, "token")
        session = emitted[0]
        self.assertEqual(session.action_plan.taxa[4].name, "Lyophyllum elephantinum")
        # Observation 20 did not load: the user is told which.
        self.assertIn("20", info.call_args.args[2])

    def test_misnamed_taxon_is_refused_before_any_observation_loads(self):
        client = Mock()
        client.get_taxa_by_ids.return_value = {
            "results": [{"id": 4, "name": "Lyophyllum decastes", "is_active": True}]
        }
        dialog = self.make_dialog(client)
        emitted = []
        dialog.session_ready.connect(emitted.append)
        with (
            patch.object(identify_setup_dialog, "load_identify_session") as load,
            patch.object(identify_setup_dialog.QMessageBox, "warning") as warning,
        ):
            dialog._start_action_plan_session(PLAN)
        load.assert_not_called()
        self.assertEqual(emitted, [])
        self.assertIn("is Lyophyllum decastes", warning.call_args.args[2])
        self.assertFalse(dialog._execution_active)

    def test_choose_action_plan_reports_whether_loading_started(self):
        dialog = self.make_dialog(Mock())
        with patch.object(
            identify_setup_dialog.QFileDialog, "getOpenFileName", return_value=("", "")
        ):
            self.assertFalse(dialog.choose_action_plan())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.csv"
            path.write_text("observation_id,action,comment\n5,comment,Hi\n")
            with (
                patch.object(
                    identify_setup_dialog.QFileDialog,
                    "getOpenFileName",
                    return_value=(str(path), ""),
                ),
                patch.object(dialog, "_start_action_plan_session") as start,
            ):
                self.assertTrue(dialog.choose_action_plan())
        self.assertEqual(start.call_args.args[0].observation_ids, (5,))

    def test_malformed_plan_files_always_get_a_message(self):
        dialog = self.make_dialog(Mock())
        header = b"observation_id,taxon_id,taxon_name,comment\n"
        contents = (
            header + b'5,4,Aus bus,"' + b"x" * 140_000,
            header + "5²,4,Aus bus,x\n".encode(),
            header + b"5" * 5000 + b",4,Aus bus,x\n",
            b"\xff\xfe\x00",
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.csv"
            for content in contents:
                path.write_bytes(content)
                with (
                    patch.object(
                        identify_setup_dialog.QFileDialog,
                        "getOpenFileName",
                        return_value=(str(path), ""),
                    ),
                    patch.object(identify_setup_dialog.QMessageBox, "warning") as warn,
                    patch.object(dialog, "_start_action_plan_session") as start,
                ):
                    self.assertFalse(dialog.choose_action_plan())
                warn.assert_called_once()
                start.assert_not_called()

    def test_plan_button_needs_sign_in_and_is_absent_when_appending(self):
        signed_out = self.make_dialog(Mock(), token="")
        self.assertFalse(signed_out._plan_button.isEnabled())
        appending = IdentifySetupDialog(
            temp_settings(), Mock(), "token", append_to_queue=True
        )
        self.addCleanup(appending.close)
        self.assertIsNone(appending._plan_button)


def _run(read, success, failure):
    try:
        value = read()
    except Exception as exc:  # noqa: BLE001 - mirrors _ReadWorker
        failure(exc)
    else:
        success(value)


if __name__ == "__main__":
    unittest.main()
