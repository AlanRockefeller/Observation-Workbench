"""The local copy of Vision is asked first, except about barcoded finds."""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QWidget

from observation_workbench.api import mycomap_vision
from observation_workbench.api.mycomap_vision import (
    MycomapVisionClient,
    MycomapVisionError,
)
from observation_workbench.services import local_vision, vision_bulk_id
from observation_workbench.services.dna_vision_engine import DNAVisionEngine
from observation_workbench.services.local_vision import LocalVision
from observation_workbench.ui import vision_bulk_id_window as bulk

ANSWER = {"answer": {"name": "Boletus edulis", "rank": "species", "confidence": 0.9}}


def response(status, body):
    return httpx.Response(status, json=body, request=httpx.Request("POST", "http://x"))


class Servers:
    """Stands in for httpx.request: a local and a live server, and who was asked what."""

    def __init__(self, local):
        self.local = local
        self.asked = []

    def __call__(self, method, url, *, headers, **_options):
        where = "local" if url.startswith("http://127.0.0.1:") else "live"
        number = int(url.rsplit("/", 1)[1])
        self.asked.append((where, number, headers["Authorization"]))
        if where == "live":
            return response(200, dict(ANSWER))
        if isinstance(self.local, Exception):
            raise self.local
        return self.local


class LocalFirstTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.local = LocalVision(Path(tmp.name))
        (self.local.folder / "local-api.key").write_text("local-key\n")
        patch = mock.patch.object(self.local, "start")
        self.start = patch.start()
        self.addCleanup(patch.stop)

    def ask(self, reply, *, barcoded=False, local="default"):
        servers = Servers(reply)
        with mock.patch.object(mycomap_vision.httpx, "request", servers):
            result = local_vision.identify_inat(
                5, "live-token", self.local if local == "default" else local, barcoded=barcoded
            )
        return result, servers.asked

    def test_a_local_answer_is_enough(self):
        result, asked = self.ask(response(200, dict(ANSWER)))
        self.assertTrue(result["answered_locally"])
        self.assertEqual(asked, [("local", 5, "Bearer local-key")])

    def test_a_refused_find_goes_to_the_live_site(self):
        result, asked = self.ask(response(409, {"code": "not_local", "detail": "DNA"}))
        self.assertNotIn("answered_locally", result)
        self.assertEqual(asked[1:], [("live", 5, "Bearer live-token")])
        self.start.assert_not_called()

    def test_a_server_that_is_off_is_started_and_the_live_site_asked(self):
        _result, asked = self.ask(httpx.ConnectError("refused"))
        self.assertEqual([a[0] for a in asked], ["local", "live"])
        self.start.assert_called_once()

    def test_a_dropped_connection_is_told_from_a_slow_answer(self):
        for error, code in (
            (httpx.ConnectTimeout("t"), "unreachable"),
            (httpx.RemoteProtocolError("closed"), "unreachable"),
            (httpx.ReadTimeout("t"), ""),
        ):
            with (
                self.subTest(type(error).__name__),
                mock.patch.object(mycomap_vision.httpx, "request", side_effect=error),
                self.assertRaises(MycomapVisionError) as caught,
            ):
                MycomapVisionClient().identify_inat(5, "token")
            self.assertEqual(caught.exception.code, code)

    def test_a_missing_key_file_goes_to_the_live_site(self):
        (self.local.folder / "local-api.key").unlink()
        _result, asked = self.ask(response(200, dict(ANSWER)))
        self.assertEqual([a[0] for a in asked], ["live"])
        self.start.assert_called_once()

    def test_a_barcoded_find_is_never_offered(self):
        _result, asked = self.ask(response(200, dict(ANSWER)), barcoded=True)
        self.assertEqual([a[0] for a in asked], ["live"])

    def test_without_a_folder_only_the_live_site_is_asked(self):
        _result, asked = self.ask(response(200, dict(ANSWER)), local=None)
        self.assertEqual([a[0] for a in asked], ["live"])

    def test_dna_vision_asks_only_the_live_site(self):
        engine = DNAVisionEngine(mock.Mock(), mock.Mock(), lambda: "token")
        self.assertIsInstance(engine.vision, MycomapVisionClient)
        self.assertEqual(engine.vision._base_url, "https://vision.mycomap.org/api/v1")


@unittest.skipUnless(sys.platform.startswith("linux"), "uses .venv/bin/python")
class ServerProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        (folder / ".venv/bin").mkdir(parents=True)
        (folder / ".venv/bin/python").symlink_to(sys.executable)
        (folder / "serve_local.py").write_text("import time; time.sleep(60)")
        self.local = LocalVision(folder)
        self.addCleanup(self.local.stop)
        patch = mock.patch.object(local_vision, "_answers", return_value=False)
        self.answers = patch.start()
        self.addCleanup(patch.stop)

    def test_starts_once_and_stops(self):
        self.local.start()
        process = self.local._process
        self.local.start()
        self.assertIs(self.local._process, process)
        self.assertIsNone(process.poll())
        self.local.stop()
        self.assertIsNotNone(process.poll())

    def test_stops_when_idle(self):
        with mock.patch.object(local_vision, "IDLE_SECONDS", 0.05):
            self.local.start()
            process = self.local._process
            process.wait(5)

    def test_one_that_is_already_running_is_left_alone(self):
        self.answers.return_value = True
        self.local.start()
        self.assertIsNone(self.local._process)

    def test_one_that_fails_is_not_restarted_at_once(self):
        self.local._script.write_text("raise SystemExit(3)")
        self.local.start()
        self.local._process.wait(10)
        with self.assertLogs(local_vision.log, "WARNING"):
            self.local.start()
        self.assertIsNone(self.local._process)


class BulkBatchTests(unittest.TestCase):
    """Which server each observation of a Vision Bulk Identify batch goes to."""

    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.asked = []
        self.live_error = None
        self.local = mock.Mock()
        self.local.identify_inat = self.ask_local
        self.window = QWidget()
        self.window.settings = SimpleNamespace(
            local_vision_folder="x",
            mycomap_vision_token="token",
            vision_token_invalidated=threading.Event(),
        )
        self.window.quota_by_token = {}
        for patch in (
            mock.patch.object(bulk, "shared_local_vision", return_value=self.local),
            mock.patch.object(bulk, "MycomapVisionClient", return_value=self),
            mock.patch.object(bulk, "_pacing", bulk._VisionPacing(gap=0)),
            mock.patch.object(bulk, "_local_pacing", bulk._VisionPacing(gap=0)),
            mock.patch.object(vision_bulk_id, "_RESULT_CACHE", type(vision_bulk_id._RESULT_CACHE)()),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def ask_local(self, oid):
        self.asked.append(("local", oid))
        if oid == 2:
            raise MycomapVisionError("DNA", status_code=409, code="not_local")
        return dict(ANSWER)

    def identify_inat(self, oid, token):
        self.asked.append(("live", oid))
        if self.live_error:
            raise self.live_error
        return dict(ANSWER)

    def run_batch(self):
        def obs(oid, barcode=""):
            return SimpleNamespace(obs_id=oid, photos=("photo",), dna_barcode_its=barcode)

        page = SimpleNamespace(observations=[obs(1), obs(2), obs(3, "ACGT"), obs(4)])
        batch = bulk._Batch(self.window, None, previous=(None, {}, set(), 0.0))
        batch._loaded(0, "page", (None, page))
        end = time.monotonic() + 10
        while not batch.ready:
            self.assertLess(time.monotonic(), end, "timed out")
            self.app.processEvents()
            time.sleep(0.002)
        return batch

    def test_refused_and_barcoded_finds_go_to_the_live_site(self):
        batch = self.run_batch()
        self.assertEqual(
            sorted(self.asked),
            [("live", 2), ("live", 3), ("local", 1), ("local", 2), ("local", 4)],
        )
        self.assertEqual(batch.failed_ids, set())
        self.assertEqual(set(batch.verdicts), {1, 2, 3, 4})

    def test_a_used_up_allowance_stops_only_the_live_site(self):
        self.live_error = MycomapVisionError("used up", status_code=429, code="quota_exceeded")
        batch = self.run_batch()
        self.assertEqual(batch.failed_ids, {2, 3})
        self.assertFalse(batch.verdicts[1].blocked)
        self.assertFalse(batch.verdicts[4].blocked)


if __name__ == "__main__":
    unittest.main()
