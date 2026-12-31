"""A copy of MycoMap Vision on this computer, asked before vision.mycomap.org.

The folder in Settings holds ``serve_local.py``, a server that speaks Vision's own API on
127.0.0.1, its ``.venv``, and ``local-api.key``. It takes about 10 GB of memory, so it is
started when first needed and stopped after a while without questions, or on exit. One that
something else started is used but never stopped.

**Finds with a DNA barcode, or going to be sequenced, must not be answered here.** They
always go to vision.mycomap.org. The server here refuses those it recognises (409
``not_local``), and :func:`identify_inat` doesn't offer it any that are known to have a
barcode. DNA + Vision ID works only on barcoded finds, so it doesn't use this module at all.
"""

from __future__ import annotations

import atexit
import logging
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from observation_workbench.api.mycomap_vision import (
    MycomapVisionClient,
    MycomapVisionError,
)

log = logging.getLogger(__name__)

PORT = 8020
BASE_URL = f"http://127.0.0.1:{PORT}/api/v1"
# The first answer takes about 8 s, later ones under a second plus reading the photos.
TIMEOUT = httpx.Timeout(45.0, connect=2.0)
IDLE_SECONDS = 20 * 60
RETRY_START_SECONDS = 5 * 60


class LocalVision:
    """The server in one folder. Methods may be called from any thread."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._client = MycomapVisionClient(BASE_URL, timeout=TIMEOUT)
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._idle: threading.Timer | None = None
        self._start_after = 0.0

    @property
    def available(self) -> bool:
        return self._python.is_file() and self._script.is_file()

    @property
    def _python(self) -> Path:
        return self.folder / ".venv" / "bin" / "python"

    @property
    def _script(self) -> Path:
        return self.folder / "serve_local.py"

    def identify_inat(self, observation_id: int) -> dict[str, Any]:
        """The local answer. Any failure means "ask vision.mycomap.org"."""
        self._put_off_stopping()
        try:
            key = (self.folder / "local-api.key").read_text().strip()
        except OSError as exc:  # the server writes it when it first starts
            self.start()
            raise MycomapVisionError("The local Vision has no key yet.") from exc
        try:
            result = self._client.identify_inat(observation_id, key)
        except MycomapVisionError as exc:
            if exc.code == "unreachable":
                self.start()
            raise
        result["answered_locally"] = True
        return result

    def start(self) -> None:
        """Start the server unless it is running, without waiting for it to load.

        Call it from a thread that lasts as long as the app, such as the Vision pool's: Linux
        ends the server together with the thread that started it.
        """
        with self._lock:
            if self._process is not None:
                if self._process.poll() is None:
                    return
                log.warning("The local Vision stopped (exit code %s)", self._process.returncode)
                self._process = None
                self._start_after = time.monotonic() + RETRY_START_SECONDS
            if time.monotonic() < self._start_after or not self.available or _answers():
                return
            env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME"}}
            env["PORT"] = str(PORT)
            # Without this, killing the app would leave the server and its memory behind.
            setpriv = shutil.which("setpriv")
            tied = [setpriv, "--pdeathsig", "TERM", "--"] if setpriv else []
            try:
                self._process = subprocess.Popen(
                    [*tied, str(self._python), str(self._script)],
                    cwd=self.folder,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                )
            except OSError as exc:
                log.warning("The local Vision could not be started: %s", exc)
                self._start_after = time.monotonic() + RETRY_START_SECONDS
                return
            log.info("Starting the local Vision in %s", self.folder)
        self._put_off_stopping()

    def stop(self) -> None:
        """Stop the server if this app started it."""
        with self._lock:
            process, self._process = self._process, None
            if self._idle is not None:
                self._idle.cancel()
                self._idle = None
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _put_off_stopping(self) -> None:
        with self._lock:
            if self._process is None:
                return
            if self._idle is not None:
                self._idle.cancel()
            self._idle = threading.Timer(IDLE_SECONDS, self.stop)
            self._idle.daemon = True
            self._idle.start()


def _answers() -> bool:
    """Whether some server is already there, started by another program."""
    try:
        httpx.get(f"{BASE_URL}/models", timeout=2.0)
    except httpx.TimeoutException:
        return True
    except httpx.HTTPError:
        return False
    return True


_shared: LocalVision | None = None
_shared_lock = threading.Lock()


def shared_local_vision(folder: str) -> LocalVision | None:
    """The one server for the folder in Settings, or None if there is none to use."""
    global _shared
    path = Path(folder).expanduser() if folder else None
    with _shared_lock:
        if _shared is not None and _shared.folder != path:
            _shared.stop()
            _shared = None
        if _shared is None and path is not None:
            _shared = LocalVision(path)
        return _shared if _shared is not None and _shared.available else None


@atexit.register
def stop_local_vision() -> None:
    if _shared is not None:
        _shared.stop()


def identify_inat(
    observation_id: int, token: str, local: LocalVision | None, *, barcoded: bool
) -> dict[str, Any]:
    """Ask the local Vision, then vision.mycomap.org if it can't or mustn't answer."""
    if local is not None and not barcoded:
        try:
            return local.identify_inat(observation_id)
        except MycomapVisionError as exc:
            log.info("Asking vision.mycomap.org about %s: %s", observation_id, exc)
    return MycomapVisionClient().identify_inat(observation_id, token)
