"""DNA + Vision ID: identify barcoded observations while the user watches.

The window never waits for the user. As soon as an observation is ready it is shown
and, if the barcode and Vision agree well enough, identified; the time to look at it is
the time the next one takes to prepare. Pressing a key or clicking an earlier entry
pauses the run, so nothing is posted unseen.
"""

from __future__ import annotations

import html
import logging
import math
import struct
import threading
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.api.client import INatClient
from observation_workbench.reconciliation.mo_client import MOClient, ReconciliationCancelled
from observation_workbench.services import dna_vision_store as status
from observation_workbench.services import mycomap_barcodes as barcodes
from observation_workbench.services import vision_bulk_id
from observation_workbench.services.dna_vision import (
    SOURCE_INAT,
    SOURCE_LABELS,
    SOURCE_MO,
    Photo,
    Remark,
    Target,
    dna_best,
    name_key,
    same_name,
    suggested_names,
    vision_names,
)
from observation_workbench.services.dna_vision_engine import (
    AUTO_REASON,
    MANUAL_REASON,
    DNAVisionEngine,
    EngineEvents,
    EngineStopped,
    INatSite,
    MONamer,
    MOSite,
    MOWriteUncertain,
    Prepared,
    connect_mo,
)
from observation_workbench.services.dna_vision_store import DNAVisionStore, ReviewedRow
from observation_workbench.services.identification_guard import (
    SKIP_ALREADY_IDENTIFIED_TARGET,
    SKIP_REASON_TEXT,
    IdentificationGuard,
    guard_skip_reason,
)
from observation_workbench.services.identify_actions import IdentifyActionManager
from observation_workbench.services.image_cache import ImageCache
from observation_workbench.services.local_taxonomy import shared_local_taxonomy
from observation_workbench.services.prefetcher import ImageFailure
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui.bulk_disagree_dialogs import _detect_image_ext
from observation_workbench.ui.dna_vision_dialogs import ChooseNameDialog, DNAVisionConfig
from observation_workbench.ui.external_links import open_external_url_silently
from observation_workbench.ui.identify_photo_panel import IdentifyPhotoPanel
from observation_workbench.ui.identify_window import _DaemonTaskPool
from observation_workbench.ui.vision_bulk_id_window import _pacing
from observation_workbench.ui.visual_bulk_thumbnails import retire_pool

log = logging.getLogger(__name__)

SESSION_KEY = "dna-vision"
# A Vision request can take minutes and the first download longer; neither may hold up
# quitting the app. An unfinished download is discarded and starts over.
_ENGINE_POOL = _DaemonTaskPool("dna-vision", max_workers=3)
DELETE_WITHIN_SECONDS = 24 * 60 * 60
_VERIFY_DELAY_MS = 5000
_MAX_VERIFICATIONS = 4
_HISTORY_LIMIT = 300
_REVIEW_LIMIT = 5000
# A key or click this soon after the window moved on was meant for the one before.
_SETTLE_SECONDS = 0.5
_THUMB = 88

GREEN, AMBER, RED = "#4caf50", "#ffb74d", "#e57373"

_STATUS_TEXT = {
    status.IDENTIFIED: "identified",
    status.APPROVED: "identified by you",
    status.CORRECTED: "corrected",
    status.REMOVED: "ID deleted",
    status.SKIPPED: "skipped",
    status.ALREADY: "already your ID",
    status.NEEDS_REVIEW: "needs review",
    status.LINKED: "identified",
}


# ---------------------------------------------------------------------------
# Background work
# ---------------------------------------------------------------------------


class _JobSignals(QObject):
    done = Signal(object)
    failed = Signal(object)


class _Job(QRunnable):
    def __init__(self, work: Callable[[], Any]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._work = work
        self.signals = _JobSignals()

    def run(self) -> None:
        try:
            result = self._work()
        except Exception as exc:
            self.signals.failed.emit(exc)
            return
        self.signals.done.emit(result)


class _WindowSignals(QObject):
    """The engine reports from its worker through these."""

    progress = Signal(str)
    # IDs go as objects: Signal(int) is 32-bit and raises once they outgrow it.
    passed_over = Signal(object, str, str)
    usage = Signal(str)
    warning = Signal(str)
    photo = Signal(object, str, object, str)  # photo ID, "thumb" or "full", QImage, size label


@dataclass(eq=False)
class _Entry:
    """One observation and this account's ID on it. A linked record on the other site
    is an entry of its own, kept in step with its ``parent``."""

    obs_id: int
    status: str
    name: str = ""
    taxon_id: int = 0
    score: int | None = None
    prepared: Prepared | None = None
    row: ReviewedRow | None = None
    write_ref: dict[str, Any] | None = None
    posted_at: float | None = None
    busy: str = ""  # what is being sent right now
    note: str = ""
    automatic: bool = False
    action_id: int = 0
    # The deletion or withdrawal that a correction started with.
    undo_id: int = 0
    # What to do once the write in progress is confirmed: (new name or None,).
    then: tuple[Target | None] | None = None
    checks: int = 0
    # An older ID that stays in place until its replacement is confirmed.
    previous: dict[str, Any] | None = None
    source: str = SOURCE_INAT
    account: str = ""
    uuid: str = ""
    linked_id: int = 0
    linked_same: bool = False  # Vision sees the same fungus in the linked record
    parent: _Entry | None = None
    mirror: _Entry | None = None
    ticket: int = 0  # the latest name lookup for a linked record

    @property
    def is_posted(self) -> bool:
        return self.status in status.POSTED or self.status == status.LINKED

    @property
    def on_inat(self) -> bool:
        return self.source == SOURCE_INAT

    @property
    def where(self) -> str:
        return f"{SOURCE_LABELS[self.source]} #{self.obs_id}"


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


class DNAVisionWindow(QMainWindow):
    session_key = SESSION_KEY

    def __init__(
        self,
        config: DNAVisionConfig,
        *,
        login: str,
        settings: AppSettings,
        client: INatClient,
        cache: ImageCache,
        store: DNAVisionStore,
        manager: IdentifyActionManager,
        read_token: Callable[[], str],
        pending: Callable[[], None],
        mo_client: MOClient | None = None,
        engine: DNAVisionEngine | None = None,
    ) -> None:
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"DNA + Vision ID — {SOURCE_LABELS[config.source]}")
        self.config, self.settings, self.client = config, settings, client
        self.cache, self.store, self.manager = cache, store, manager
        self.read_token = read_token
        self.on_inat = config.source == SOURCE_INAT
        self.account = login if self.on_inat else config.mo_login
        self.other_source = SOURCE_MO if self.on_inat else SOURCE_INAT
        # Empty when there is no account to identify linked records with.
        self.other_account = (config.mo_login if config.mo_api_key else "") if self.on_inat else login
        self.mo_client = mo_client
        if mo_client is None and (not self.on_inat or self.other_account):
            self.mo_client = MOClient()
        self.namer: MONamer | None = None
        self.engine = engine
        self.taxonomy = shared_local_taxonomy(settings.cache_dir)
        self.taxonomy.ensure_started()

        self.entries: dict[int, _Entry] = {}
        self.mirrors: dict[int, _Entry] = {}  # linked records, by their own number
        self.items: dict[int, QListWidgetItem] = {}
        self.current: _Entry | None = None
        self.held: Prepared | None = None  # ready, but the user is looking at something
        self.automatic = config.auto_count > 0
        self.paused = False
        self.resume_after_change = False
        self.auto_done = 0
        self.auto_goal = config.auto_count
        self.working = False
        self.opening = 0
        self.passed = 0
        self.failed = 0
        self.photo_index = 0
        self.shown_at = 0.0
        self.unsent: set[_Entry] = set()  # Mushroom Observer IDs still waiting their turn
        self.closed = False
        self.cancelled = threading.Event()
        self._jobs: set[_JobSignals] = set()
        self._sound: Any = None

        self.pool = _ENGINE_POOL  # the engine and barcode updates
        # Unparented and retired on close, so closing never waits for the network.
        self.reads = QThreadPool()  # reopening entries, looking up names
        self.reads.setMaxThreadCount(1)
        self.photos = QThreadPool()
        self.photos.setMaxThreadCount(4)
        self.writes = QThreadPool()  # Mushroom Observer only; one write at a time
        self.writes.setMaxThreadCount(1)
        self._images: dict[tuple[int, str], tuple[QImage, str]] = {}
        self._wanted: set[tuple[int, str]] = set()

        self.signals = _WindowSignals()
        self.signals.progress.connect(self._progress)
        self.signals.passed_over.connect(self._passed_over)
        self.signals.usage.connect(self._usage)
        self.signals.warning.connect(self._tell)
        self.signals.photo.connect(self._photo_loaded)

        self._build(pending)
        self._load_lists()
        manager.action_changed.connect(self._action_changed)
        if self.on_inat:
            manager.authentication_context_changed.connect(self._account_changed)
        QTimer.singleShot(0, self._begin)

    # -- layout -----------------------------------------------------------

    def _build(self, pending: Callable[[], None]) -> None:
        root = QWidget()
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(8, 8, 8, 4)

        bar = QHBoxLayout()
        outer.addLayout(bar)
        self.run_button = self._button("Pause (Space)", self._toggle_run)
        bar.addWidget(self.run_button)
        self.counter = QLabel()
        bar.addWidget(self.counter)
        self.activity = QLabel("Starting…")
        self.activity.setTextFormat(Qt.TextFormat.PlainText)
        self.activity.setMinimumWidth(80)
        bar.addWidget(self.activity, 1)
        self.usage_label = QLabel()
        bar.addWidget(self.usage_label)
        bar.addWidget(QLabel("Automatic at"))
        self.cutoff = QSpinBox()
        self.cutoff.setRange(1, 100)
        self.cutoff.setValue(self.config.cutoff)
        self.cutoff.setToolTip("Lower scores wait for you. Applies from the next observation.")
        self.cutoff.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.cutoff.editingFinished.connect(self.cutoff.clearFocus)
        self.cutoff.valueChanged.connect(
            lambda value: self.settings.update_dna_vision_state(cutoff=value)
        )
        bar.addWidget(self.cutoff)
        if self.on_inat:
            bar.addWidget(self._button("Pending actions", pending))

        split = QSplitter()
        outer.addWidget(split, 1)

        side = QWidget()
        column = QVBoxLayout(side)
        column.setContentsMargins(0, 0, 0, 0)
        self.review_title = QLabel()
        column.addWidget(self.review_title)
        self.review_list = self._list()
        column.addWidget(self.review_list, 2)
        self.done_title = QLabel()
        column.addWidget(self.done_title)
        self.done_list = self._list()
        column.addWidget(self.done_list, 3)
        split.addWidget(side)

        middle = QWidget()
        column = QVBoxLayout(middle)
        column.setContentsMargins(4, 0, 4, 0)
        head = QHBoxLayout()
        column.addLayout(head)
        self.score = QLabel("–")
        font = self.score.font()
        font.setPointSizeF(max(font.pointSizeF(), 9) * 3.6)
        font.setBold(True)
        self.score.setFont(font)
        self.score.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.score.setMinimumWidth(self.score.fontMetrics().horizontalAdvance("100") + 24)
        self.score.setToolTip("How sure we are that the barcode's name belongs here (0–100)")
        head.addWidget(self.score)
        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.RichText)
        self.title.setWordWrap(True)
        head.addWidget(self.title, 1)
        self.panel = IdentifyPhotoPanel()
        self.panel.retry_requested.connect(self._retry_photo)
        column.addWidget(self.panel, 1)
        self.strip = QListWidget()
        self.strip.setViewMode(QListView.ViewMode.IconMode)
        self.strip.setFlow(QListView.Flow.LeftToRight)
        self.strip.setWrapping(False)
        self.strip.setMovement(QListView.Movement.Static)
        self.strip.setIconSize(QSize(_THUMB, _THUMB))
        self.strip.setGridSize(QSize(_THUMB + 10, _THUMB + 22))
        self.strip.setFixedHeight(_THUMB + 40)
        self.strip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.strip.itemClicked.connect(lambda item: self._show_photo(self.strip.row(item)))
        column.addWidget(self.strip)
        self.names_row = QHBoxLayout()
        column.addLayout(self.names_row)
        actions = QHBoxLayout()
        column.addLayout(actions)
        self.approve_button = self._button("Identify", self._approve)
        self.choose_button = self._button("Another name… (I)", self._choose)
        self.skip_button = self._button("Skip (S)", self._skip)
        self.delete_button = self._button("Delete my ID (Del)", self._delete)
        self.open_button = self._button("Open in browser (O)", self._open)
        self.link_button = self._button("", self._identify_linked)
        self.link_button.setToolTip("Post the same name on the linked record")
        for button in (
            self.approve_button,
            self.choose_button,
            self.skip_button,
            self.delete_button,
            self.open_button,
            self.link_button,
        ):
            actions.addWidget(button)
        actions.addStretch(1)
        split.addWidget(middle)

        self.info = QTextBrowser()
        self.info.setOpenLinks(False)
        self.info.anchorClicked.connect(lambda url: open_external_url_silently(url))
        split.addWidget(self.info)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setStretchFactor(2, 0)
        split.setSizes([250, 900, 400])

        for key, slot in (
            (Qt.Key.Key_Space, self._toggle_run),
            (Qt.Key.Key_Return, self._approve),
            (Qt.Key.Key_Enter, self._approve),
            (Qt.Key.Key_I, self._choose),
            (Qt.Key.Key_S, self._skip),
            (Qt.Key.Key_Delete, self._delete),
            (Qt.Key.Key_O, self._open),
            (Qt.Key.Key_L, self._identify_linked),
            (Qt.Key.Key_Left, lambda: self._show_photo(self.photo_index - 1)),
            (Qt.Key.Key_Right, lambda: self._show_photo(self.photo_index + 1)),
        ):
            QShortcut(QKeySequence(key), self, activated=partial(self._key, slot))
        self._refresh_buttons()

    def _key(self, slot: Callable[[], Any]) -> None:
        if self.cutoff.hasFocus():
            self.cutoff.clearFocus()  # Enter after typing a cutoff isn't "Identify"
        else:
            slot()

    def _just_moved_on(self) -> bool:
        """The run replaced the observation as the user was reacting to the last one."""
        running = self.automatic and not self.paused
        return running and time.monotonic() - self.shown_at < _SETTLE_SECONDS

    @staticmethod
    def _button(text: str, slot: Callable[[], Any]) -> QPushButton:
        button = QPushButton(text)
        # Space and Enter are shortcuts here; a focused button would take them.
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(lambda _checked=False: slot())
        return button

    def _list(self) -> QListWidget:
        widget = QListWidget()
        widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        widget.setWordWrap(True)
        widget.setAlternatingRowColors(True)
        widget.itemClicked.connect(self._item_clicked)
        return widget

    # -- starting -----------------------------------------------------------

    def _run(
        self,
        pool: QThreadPool | _DaemonTaskPool,
        work: Callable[[], Any],
        done: Callable[[Any], None],
        failed: Callable[[Exception], None],
    ) -> None:
        job = _Job(work)
        signals = job.signals
        self._jobs.add(signals)

        def finish(callback, value):
            self._jobs.discard(signals)
            if not self.closed:
                callback(value)

        signals.done.connect(partial(finish, done), Qt.ConnectionType.QueuedConnection)
        signals.failed.connect(partial(finish, failed), Qt.ConnectionType.QueuedConnection)
        # Keep queued callbacks on the GUI thread: the signal object lives there.
        pool.start(job)

    def _load_lists(self) -> None:
        for wanted, limit in (
            ((status.NEEDS_REVIEW,), _REVIEW_LIMIT),
            ((*status.POSTED, status.REMOVED), _HISTORY_LIMIT),
        ):
            for row in reversed(
                self.store.rows(self.config.source, self.account, wanted, limit)
            ):
                entry = _Entry(
                    row.observation_id,
                    row.status,
                    row.name,
                    row.taxon_id,
                    row.score,
                    row=row,
                    write_ref=row.write_ref,
                    posted_at=row.posted_at,
                    source=self.config.source,
                    account=self.account,
                    linked_id=int(row.evidence.get("linked") or 0),
                    linked_same=bool(row.evidence.get("linked_same")),
                )
                self.entries[entry.obs_id] = entry
                self._catch_up(entry)
                self._load_mirror(entry)
                self._place(entry)
        self._refresh_titles()

    def _load_mirror(self, entry: _Entry) -> None:
        if not entry.linked_id or not self.other_account or entry.linked_id in self.mirrors:
            return
        row = self.store.get(self.other_source, self.other_account, entry.linked_id)
        if row is None or row.status != status.LINKED or not row.name:
            return
        mirror = self._new_mirror(entry)
        mirror.status, mirror.name, mirror.taxon_id = status.LINKED, row.name, row.taxon_id
        mirror.write_ref, mirror.posted_at = row.write_ref, row.posted_at
        self._catch_up(mirror)

    def _new_mirror(self, entry: _Entry) -> _Entry:
        entry.mirror = _Entry(
            entry.linked_id,
            status.NEEDS_REVIEW,
            source=self.other_source,
            account=self.other_account,
            parent=entry,
        )
        self.mirrors[entry.linked_id] = entry.mirror
        return entry.mirror

    def _catch_up(self, entry: _Entry) -> None:
        """The Identify journal carries on after this window closes. Learn how an ID or
        a correction that was under way ended."""
        if not entry.is_posted:
            return
        if not entry.on_inat:
            if entry.posted_at is None:
                entry.note = "not confirmed; check it on Mushroom Observer"
            return
        ref = entry.write_ref or {}
        entry.action_id = int(ref.get("action_id") or 0)
        undo = self._journal(entry.obs_id, int(ref.get("undo_id") or 0))
        if undo and undo.get("state") == "confirmed":
            entry.status, entry.posted_at, entry.write_ref = status.NEEDS_REVIEW, None, {}
            entry.note = "your old ID was deleted, but the window closed before a new one was posted"
            self._save(entry, status=entry.status, posted_at=None, write_ref={})
            return
        if entry.posted_at is not None:
            return
        action = self._journal(entry.obs_id, entry.action_id) or {}
        state = action.get("state")
        if state == "confirmed":
            entry.posted_at = float(action.get("confirmed_at") or action.get("updated_at") or 0)
            self._save(entry, posted_at=entry.posted_at)
        elif state in {"cancelled", "failed_terminal", None}:
            entry.status, entry.note = status.NEEDS_REVIEW, "it wasn’t posted last time"
            self._save(entry, status=entry.status, write_ref={})
        else:
            entry.note = "not confirmed yet; see Pending actions"

    def _begin(self) -> None:
        if self.closed:
            return
        database = barcodes.status()
        if self.engine is None and not database["ready"]:
            self._run(
                self.pool,
                lambda: barcodes.update(self.signals.progress.emit),
                lambda _info: self._connect(),
                self._cannot_start,
            )
            return
        if self.engine is None and database["stale"]:
            # The old copy stays in use until the new one is complete.
            self._run(
                self.pool,
                barcodes.update,
                lambda info: log.info("MycoMap barcodes updated to %s", info["version"]),
                lambda exc: self.statusBar().showMessage(
                    f"MycoMap’s barcodes couldn’t be updated ({exc}). Using version {database['version']}.",
                    20000,
                ),
            )
        self._connect()

    def _cannot_start(self, exc: Exception) -> None:
        self.automatic = False
        self.activity.setText("Stopped")
        self._refresh_buttons()
        QMessageBox.warning(self, "DNA + Vision ID", str(exc))

    def _connect(self) -> None:
        if self.engine is not None or self.mo_client is None:
            self._ready(None)
            return
        self.activity.setText("Checking your Mushroom Observer key…")
        self._run(
            self.pool,
            lambda: connect_mo(
                self.mo_client,
                self.config.mo_login,
                self.config.mo_api_key,
                self.cancelled.is_set,
            ),
            self._ready,
            self._go_on_without_mo if self.on_inat else self._cannot_start,
        )

    def _go_on_without_mo(self, exc: Exception) -> None:
        answer = QMessageBox.question(
            self,
            "DNA + Vision ID",
            f"{exc}\n\nContinue on iNaturalist only? Linked Mushroom Observer records "
            "won’t be checked or identified.",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.other_account = ""
            self._ready(None)
        else:
            self.close()

    def _mo_site(self, mo_account: tuple[int, str]) -> MOSite:
        user_id, login = mo_account
        self.namer = MONamer(self.mo_client, user_id, self.config.mo_api_key)
        self.settings.reconciliation_last_mo_login = login
        self.settings.update_dna_vision_state(mo_user_id=user_id, mo_user_login=login)
        if self.config.mo_remember_key:
            self.settings.store_reconciliation_mo_api_key(user_id, self.config.mo_api_key)
        else:
            self.settings.clear_reconciliation_mo_api_key(user_id)
        return MOSite(
            self.mo_client,
            self.config.mo_login,
            user_id,
            store=self.store,
            observer="" if self.on_inat else self.config.mo_observer,
            warn=self.signals.warning.emit,
        )

    def _ready(self, mo_account: tuple[int, str] | None) -> None:
        if self.engine is None:
            mo = self._mo_site(mo_account) if mo_account else None
            if self.on_inat:
                site = INatSite(self.client, self.account, self.read_token, self.config.params)
                other = mo
            else:
                site = mo
                other = (
                    INatSite(self.client, self.other_account, self.read_token)
                    if self.other_account
                    else None
                )
            self.engine = DNAVisionEngine(
                site,
                self.store,
                vision_token=lambda: self.settings.mycomap_vision_token,
                other=other,
                vision_delay=_pacing.delay,
                vision_started=lambda: _pacing.starts.append(time.monotonic()),
            )
        self.engine.events = EngineEvents(
            progress=self.signals.progress.emit,
            passed_over=self.signals.passed_over.emit,
            usage=lambda result: self.signals.usage.emit(vision_bulk_id.usage_text(result)),
        )
        if self.automatic:
            self._advance()
        else:
            self._finish_run("")

    # -- the automatic run ----------------------------------------------------

    def _advance(self) -> None:
        """Prepare the next observation, unless the user is looking at one."""
        if self.closed or not self.automatic or self.paused or self.working:
            return
        if self.held is not None:
            prepared, self.held = self.held, None
            self._accept(prepared)
            return
        if self.auto_done >= self.auto_goal:
            count = f"{self.auto_done} observation" + ("" if self.auto_done == 1 else "s")
            self._finish_run(f"{count} identified automatically.")
            return
        self.working = True
        engine = self.engine
        engine.is_known_name = self._known_name if self.taxonomy.ready else None

        def work() -> Prepared | None:
            prepared = engine.next(self.cancelled.is_set)
            if prepared is not None and prepared.subject.photos:
                # Have the first photo on disk, so it shows the moment the name does.
                try:
                    self._photo_bytes(prepared.subject.photos[0], "full")
                except Exception:
                    log.debug("First photo failed", exc_info=True)
            return prepared

        self._run(self.pool, work, self._prepared, self._preparing_failed)
        self._refresh_buttons()

    def _known_name(self, name: str) -> bool:
        wanted = name_key(name)
        return any(
            wanted in (name_key(match.scientific_name), name_key(match.matched_name))
            for match in self.taxonomy.search(name, limit=5)
        )

    def _prepared(self, prepared: Prepared | None) -> None:
        self.working = False
        if prepared is None:
            self._finish_run("No more barcoded observations to look at.")
        elif self.paused:
            self.held = prepared
            self.activity.setText(f"Paused · #{prepared.obs_id} is ready")
        else:
            self._accept(prepared)

    def _preparing_failed(self, exc: Exception) -> None:
        self.working = False
        if isinstance(exc, EngineStopped):
            return
        self._pause(f"Stopped: {exc}")

    def _accept(self, prepared: Prepared) -> None:
        assessment = prepared.assessment
        target = prepared.target
        entry = _Entry(
            prepared.obs_id,
            status.NEEDS_REVIEW,
            assessment.dna_name,
            target.taxon_id if target else 0,
            assessment.score,
            source=self.config.source,
            account=self.account,
        )
        self._attach(entry, prepared)
        self.entries[entry.obs_id] = entry
        # Saved before posting, so Vision isn't asked again whatever happens next.
        self._save(
            entry,
            status=entry.status,
            name=entry.name,
            taxon_id=entry.taxon_id,
            score=entry.score,
            evidence=prepared.evidence(),
        )
        if target is not None and assessment.automatic(self.cutoff.value()):
            self.auto_done += 1
            entry.automatic = True
            self._show(entry)
            self._post(entry, target, status.IDENTIFIED)
        else:
            self._place(entry)
            self.statusBar().showMessage(
                f"#{entry.obs_id} set aside for you: {self._why(entry)}", 15000
            )
            if self.current is None:
                self._show(entry)
        self._refresh_titles()
        self._advance()

    @staticmethod
    def _attach(entry: _Entry, prepared: Prepared) -> None:
        entry.prepared, entry.uuid = prepared, prepared.subject.uuid
        entry.linked_id = prepared.linked_id
        if prepared.linked is not None:
            entry.linked_same = prepared.linked.same

    def _why(self, entry: _Entry) -> str:
        assessment = entry.prepared.assessment if entry.prepared else None
        if assessment and assessment.review_reasons:
            return assessment.review_reasons[0]
        return f"it scored {entry.score}, below {self.cutoff.value()}"

    def _finish_run(self, message: str) -> None:
        """Hand over to the user: play the sound and start on the review list."""
        ran = self.automatic
        self.automatic = self.paused = False
        waiting = self._waiting()
        text = f"{len(waiting)} waiting for your review." if waiting else "Nothing is waiting for review."
        self.activity.setText(f"{message} {text}".strip())
        if ran and self.config.sound:
            self._chime()
            QApplication.alert(self)
        self._refresh_buttons()
        if waiting:
            self._show(waiting[0])

    def _waiting(self) -> list[_Entry]:
        entries = []
        for index in range(self.review_list.count()):
            entry = self.entries.get(self.review_list.item(index).data(Qt.ItemDataRole.UserRole))
            if entry and entry.status == status.NEEDS_REVIEW and not entry.busy:
                entries.append(entry)
        return entries

    def _toggle_run(self) -> None:
        if not self.engine:
            return
        if not self.automatic:
            self.auto_goal = self.auto_done + (self.config.auto_count or 25)
            self.automatic, self.paused = True, False
            self._resume()
        elif self.paused:
            self._resume()
        else:
            self._pause("Paused")

    def _pause(self, message: str) -> None:
        self.paused = True
        self.resume_after_change = False
        self.activity.setText(message)
        self._refresh_buttons()

    def _resume(self) -> None:
        self.paused = self.resume_after_change = False
        # Another workflow's trouble can have revoked permission to send these.
        stalled = [
            e.undo_id or e.action_id
            for e in (*self.entries.values(), *self.mirrors.values())
            if e.busy and (e.undo_id or e.action_id)
        ]
        self.manager.request_dispatch_actions(
            i for i in stalled if not self.manager.is_dispatch_authorized(i)
        )
        self.activity.setText("Working…")
        self._refresh_buttons()
        self._advance()

    def _look_away(self) -> None:
        """The user wants to look at something: hold the run until they are done."""
        if self.automatic and not self.paused:
            self._pause("Paused while you look at this. Space continues.")
            self.resume_after_change = True

    def _changed(self) -> None:
        """The user dealt with what they stopped for."""
        if self.automatic:
            if self.resume_after_change:
                self._resume()
            return
        waiting = self._waiting()
        if waiting:
            self._show(waiting[0])
        else:
            self.activity.setText("Everything is reviewed.")

    # -- posting --------------------------------------------------------------

    def _save(self, entry: _Entry, **values: Any) -> None:
        """Also called from the worker that writes to Mushroom Observer."""
        if entry.parent is not None and "status" in values:
            if values["status"] == status.NEEDS_REVIEW:
                # Nothing was posted there, so a run on that site may look at it.
                self.store.forget_linked(entry.source, entry.account, entry.obs_id)
                return
            if values["status"] in (*status.POSTED, status.REMOVED):
                if values["status"] == status.REMOVED:
                    values["name"] = ""
                values["status"] = status.LINKED
        self.store.save(entry.source, entry.account, entry.obs_id, **values)

    def _post(
        self,
        entry: _Entry,
        target: Target,
        outcome: str,
        *,
        plain: bool = False,
        replaces_old: bool = False,
    ) -> None:
        """Send one identification. ``plain`` skips the disagreement check, which
        would compare a correction with the ID it replaces. ``replaces_old`` means
        that the earlier ID is still there and stands if this one fails."""
        entry.previous = (
            {
                "status": entry.status,
                "name": entry.name,
                "taxon_id": entry.taxon_id,
                "write_ref": entry.write_ref or {},
                "posted_at": entry.posted_at,
            }
            if replaces_old
            else None
        )
        entry.name, entry.taxon_id = target.name, target.taxon_id
        entry.status, entry.busy, entry.note = outcome, "posting…", ""
        entry.posted_at, entry.then, entry.undo_id, entry.checks = None, None, 0, 0
        if entry.on_inat:
            self._post_inat(entry, target, plain)
        else:
            entry.write_ref = {}
            self._save(entry, status=outcome, name=target.name, taxon_id=target.taxon_id,
                       write_ref={}, posted_at=None)
            self._mo_write(
                entry,
                partial(
                    self.namer.apply,
                    entry.obs_id,
                    target.taxon_id,
                    self.cancelled.is_set,
                    reason=AUTO_REASON if entry.automatic and outcome == status.IDENTIFIED else MANUAL_REASON,
                    only_if_new=outcome == status.IDENTIFIED,
                ),
            )
        self._place(entry)
        self._redraw(entry)

    def _post_inat(self, entry: _Entry, target: Target, plain: bool) -> None:
        guard = None
        if not plain:
            guard = IdentificationGuard(
                skip_dna_barcode=False,
                skip_if_identified=entry.status == status.IDENTIFIED,
            )
        try:
            result = self.manager.queue_identification(
                account_login=entry.account,
                observation_id=entry.obs_id,
                observation_uuid=entry.uuid,
                taxon_id=target.taxon_id,
                disagreement=None if plain else target.disagreement,
                guard=guard,
            )
        except ValueError as exc:
            self._not_posted(entry, str(exc))
            return
        entry.action_id = result.action_id
        entry.write_ref = {"action_id": entry.action_id}
        self._save(entry, status=entry.status, name=entry.name, taxon_id=entry.taxon_id,
                   write_ref=entry.write_ref, posted_at=None)
        self._dispatch(entry, entry.action_id)

    def _dispatch(self, entry: _Entry, action_id: int) -> None:
        _sent, rejected = self.manager.request_dispatch_actions_with_results((action_id,))
        # A duplicate of an ID that is already on its way isn't "queued" any more.
        if rejected and (self._journal(entry.obs_id, action_id) or {}).get("state") == "queued":
            self._pause(rejected[0].reason)

    def _journal(self, obs_id: int, action_id: int) -> dict[str, Any] | None:
        return next(
            (
                action
                for action in self.manager.actions_for_observation(obs_id)
                if int(action["local_action_id"]) == int(action_id)
            ),
            None,
        )

    def _posted(self, entry: _Entry, when: float) -> None:
        entry.busy, entry.posted_at, entry.checks, entry.previous = "", when, 0, None
        self._save(entry, status=entry.status, posted_at=when, write_ref=entry.write_ref or {})
        then, entry.then = entry.then, None
        if then is not None:
            self._replace(entry, then[0])
            return
        self._place(entry)
        self._redraw(entry)
        self._sync_linked(entry)

    def _not_posted(self, entry: _Entry, why: str, *, outcome: str = status.NEEDS_REVIEW) -> None:
        """Nothing reached the site, so the observation goes back to the user."""
        if entry.parent is None and entry.automatic and entry.status == status.IDENTIFIED:
            self.auto_done = max(0, self.auto_done - 1)
        entry.automatic = False
        entry.busy, entry.note, entry.then = "", why, None
        old, entry.previous = entry.previous, None
        if old is not None:
            entry.note = f"still {old['name']}: {why}"
        else:
            old = {"status": outcome, "write_ref": {}, "posted_at": None}
        for key, value in old.items():
            setattr(entry, key, value)
        entry.action_id = int((entry.write_ref or {}).get("action_id") or 0)
        self._save(entry, **old)
        self._place(entry)
        self._redraw(entry)
        self.statusBar().showMessage(f"{entry.where} wasn’t identified: {why}", 20000)
        self._sync_linked(entry)  # an ID this one was meant to replace must not live on there

    def _action_changed(self, action: dict[str, Any]) -> None:
        # The Identify journal is about iNaturalist only.
        entries = self.entries if self.on_inat else self.mirrors
        entry = entries.get(int(action.get("observation_id") or 0))
        if entry is None or self.closed:
            return
        action_id = int(action["local_action_id"])
        if action_id and action_id == entry.undo_id:
            self._undo_changed(entry, action)
        elif action_id and action_id == entry.action_id and not entry.undo_id:
            self._id_changed(entry, action)

    def _id_changed(self, entry: _Entry, action: dict[str, Any]) -> None:
        state = str(action.get("state") or "")
        if state == "confirmed":
            if entry.is_posted and entry.posted_at is None:
                self._posted(entry, float(action.get("confirmed_at") or time.time()))
        elif state in {"submitted_unverified", "ambiguous"}:
            self._check_later(entry, entry.action_id, state)
        elif state == "cancelled" and entry.busy:
            reason = guard_skip_reason(action.get("last_error_json"))
            if reason == SKIP_ALREADY_IDENTIFIED_TARGET:
                self._not_posted(entry, SKIP_REASON_TEXT[reason], outcome=status.ALREADY)
            else:
                self._not_posted(entry, SKIP_REASON_TEXT.get(reason, "it was cancelled"))
        elif state in {"failed_retryable", "failed_terminal"} and entry.busy:
            entry.busy = ""  # or cancelling would report back as another failure
            self.manager.cancel_unposted(entry.action_id)
            self._not_posted(entry, "iNaturalist refused it")
            if self.automatic and not self.paused:
                self._pause("Stopped: iNaturalist refused an identification. Space continues.")

    def _check_later(self, entry: _Entry, action_id: int, state: str) -> None:
        """Read the observation again to learn whether a write landed. Never resends."""
        if entry.checks >= _MAX_VERIFICATIONS:
            entry.busy, entry.then = "", None
            entry.note = "couldn’t be confirmed; see Pending actions"
            self._place(entry)
            self._redraw(entry)
            return
        if state == "ambiguous" and self.automatic and not self.paused:
            self._pause("Stopped: the connection failed while posting. Space continues.")
        entry.busy = "checking…"
        self._place(entry)

        def check() -> None:
            if self.closed or action_id not in (entry.action_id, entry.undo_id):
                return
            # The manager does one thing at a time, so it may be busy with another ID.
            if self.manager.verify_again(action_id):
                entry.checks += 1
            elif (self._journal(entry.obs_id, action_id) or {}).get("state") == state:
                QTimer.singleShot(_VERIFY_DELAY_MS, check)

        QTimer.singleShot(_VERIFY_DELAY_MS, check)

    # -- Mushroom Observer writes ------------------------------------------------

    def _mo_write(self, entry: _Entry, write: Callable[[], dict[str, Any]]) -> None:
        unsent = self.unsent
        unsent.add(entry)

        def work() -> tuple[dict[str, Any], float]:
            unsent.discard(entry)
            try:
                ref, when = write(), time.time()
            except ReconciliationCancelled:
                self._save(entry, status=status.NEEDS_REVIEW, write_ref={})
                raise
            # Saved here so that closing the window can't lose track of the ID.
            self._save(entry, write_ref=ref, posted_at=when)
            return ref, when

        def done(result: tuple[dict[str, Any], float]) -> None:
            entry.write_ref = result[0]
            self._posted(entry, result[1])

        self._run(self.writes, work, done, partial(self._mo_failed, entry))

    def _mo_failed(self, entry: _Entry, exc: Exception) -> None:
        if isinstance(exc, MOWriteUncertain):
            entry.busy, entry.then, entry.note = "", None, str(exc)
            self._place(entry)
            self._redraw(entry)
            if self.automatic and not self.paused:
                self._pause(f"Stopped: {exc}")
            return
        why = "the window closed" if isinstance(exc, ReconciliationCancelled) else str(exc)
        self._not_posted(entry, why)

    # -- corrections ---------------------------------------------------------------

    def _replace(self, entry: _Entry, target: Target | None) -> None:
        """Take back an ID that was posted, then post another name if there is one."""
        if entry.busy:
            entry.then = (target,)
            entry.note = "will change as soon as the first ID is confirmed"
            self._place(entry)
            self._redraw(entry)
            return
        if target is not None and target.taxon_id == entry.taxon_id:
            self.statusBar().showMessage(f"It is already identified as {entry.name}.", 8000)
            return
        if entry.on_inat:
            self._replace_inat(entry, target)
        else:
            self._replace_mo(entry, target)

    def _replace_inat(self, entry: _Entry, target: Target | None) -> None:
        action_id = int((entry.write_ref or {}).get("action_id") or entry.action_id or 0)
        action = self._journal(entry.obs_id, action_id) or {}
        uuid = str(action.get("write_response_uuid") or "")
        recent = time.time() - float(entry.posted_at or 0) < DELETE_WITHIN_SECONDS
        if action.get("state") != "confirmed" or not uuid:
            if target is None:
                self._tell("This ID can’t be deleted from here because it was never confirmed. "
                           "Open the observation to delete it there.")
            else:
                self._post(entry, target, status.CORRECTED, plain=True)
            return
        if not recent and target is not None:
            # A new ID makes the old one “withdrawn”, as on the website.
            self._post(entry, target, status.CORRECTED, plain=True, replaces_old=True)
            return
        undo = self.manager.queue_deletion if recent else self.manager.queue_withdrawal
        result = undo(
            account_login=entry.account,
            observation_id=entry.obs_id,
            observation_uuid=str(action["observation_uuid"]),
            identification_uuid=uuid,
            taxon_id=entry.taxon_id,
        )
        entry.undo_id, entry.then, entry.checks = result.action_id, (target,), 0
        entry.write_ref = {"action_id": action_id, "undo_id": entry.undo_id}
        self._save(entry, write_ref=entry.write_ref)
        entry.busy = "deleting the old ID…" if recent else "withdrawing the old ID…"
        self._place(entry)
        self._redraw(entry)
        self._dispatch(entry, entry.undo_id)

    def _undo_changed(self, entry: _Entry, action: dict[str, Any]) -> None:
        state = str(action.get("state") or "")
        if state == "confirmed":
            self._undone(entry, "")
        elif state in {"submitted_unverified", "ambiguous"}:
            self._check_later(entry, entry.undo_id, state)
        elif state in {"failed_terminal", "failed_retryable", "cancelled"} and entry.busy:
            target = entry.then[0] if entry.then else None
            undo_id, entry.undo_id = entry.undo_id, 0
            entry.write_ref = {"action_id": entry.action_id}
            self._save(entry, write_ref=entry.write_ref)
            self.manager.cancel_unposted(undo_id)
            if target is not None:
                # The correct name matters most; the old ID then shows as withdrawn.
                self._undone(entry, "the old ID couldn’t be deleted, so it shows as withdrawn", target)
                return
            entry.busy, entry.then, entry.note = "", None, "the ID couldn’t be deleted"
            self._place(entry)
            self._redraw(entry)

    def _undone(self, entry: _Entry, note: str, target: Target | None = None) -> None:
        """The old ID is out of the way. A given ``target`` means that it isn't."""
        still_there = target is not None and entry.on_inat
        if target is None and entry.then:
            target = entry.then[0]
        entry.undo_id, entry.then, entry.busy = 0, None, ""
        if target is not None:
            self._post(entry, target, status.CORRECTED, plain=True, replaces_old=still_there)
            entry.note = note
            self._place(entry)
            return
        entry.status, entry.note, entry.posted_at = status.REMOVED, note, None
        entry.action_id, entry.write_ref = 0, {}
        self._save(entry, status=status.REMOVED, write_ref={}, posted_at=None)
        self._place(entry)
        self._redraw(entry)
        self._sync_linked(entry)

    def _replace_mo(self, entry: _Entry, target: Target | None) -> None:
        ref = dict(entry.write_ref or {})
        if not ref.get("naming_id"):
            self._tell("This ID was never confirmed. Open the observation to check it there first.")
            return
        recent = time.time() - float(entry.posted_at or 0) < DELETE_WITHIN_SECONDS
        entry.busy = "removing the old name…"
        self._place(entry)
        self._redraw(entry)
        self._run(
            self.writes,
            partial(self.namer.remove, entry.obs_id, ref, recent=recent, cancelled=self.cancelled.is_set),
            lambda left: self._undone(entry, left, target),
            partial(self._mo_undo_failed, entry),
        )

    def _mo_undo_failed(self, entry: _Entry, exc: Exception) -> None:
        entry.busy, entry.note = "", str(exc)
        self._place(entry)
        self._redraw(entry)

    # -- the linked record on the other site --------------------------------------------

    def _identify_linked(self) -> None:
        """The user wants it there whatever Vision made of its photos."""
        if self.current is not None and self.link_button.isVisibleTo(self) and self.link_button.isEnabled():
            self._sync_linked(self.current, asked=True)

    def _can_link(self, entry: _Entry) -> bool:
        """The ID stands here, and could still be made on the linked record."""
        mirror = entry.mirror
        return bool(
            entry.parent is None
            and entry.linked_id
            and self.engine is not None
            and self.engine.other is not None
            and entry.is_posted
            and entry.posted_at
            and not entry.busy
            and not (mirror and (mirror.busy or mirror.is_posted or mirror.status == status.ALREADY))
        )

    def _sync_linked(self, entry: _Entry, *, asked: bool = False) -> None:
        """Give the linked record the name that was just confirmed here, or take our ID
        back there when it was deleted here."""
        if entry.parent is not None or not entry.linked_id:
            return
        if self.engine is None or self.engine.other is None:
            return
        mirror = entry.mirror
        live = mirror is not None and mirror.is_posted
        if not entry.is_posted:
            if live:
                self._replace(mirror, None)
            return
        if entry.busy or not entry.posted_at:
            return
        name = entry.name
        if live and not mirror.busy and same_name(mirror.name, name):
            return
        if mirror is None:
            holder = self.mirrors.get(entry.linked_id)
            if holder is not None:
                self._tell(f"{holder.where} is already linked to #{holder.parent.obs_id}.")
                return
            mirror = self._new_mirror(entry)
        if not live and not asked and not entry.linked_same:
            mirror.note = "not identified: Vision doesn’t see the same fungus in its photos"
            self._place(entry)
            self._redraw(entry)
            return
        mirror.ticket += 1
        ticket = mirror.ticket
        if not live:
            mirror.busy, mirror.note = "looking up the name…", ""
        self._place(entry)
        self._redraw(entry)
        site, linked_id = self.engine.other, entry.linked_id

        def find() -> tuple[Any, Target | None, str]:
            subject = site.load_linked(linked_id, self.cancelled.is_set)
            if subject is None:
                raise LookupError("the linked record couldn’t be loaded")
            return (subject, *site.resolve(name, subject, self.cancelled.is_set))

        def found(result: tuple[Any, Target | None, str]) -> None:
            if ticket != mirror.ticket:
                return
            subject, target, problem = result
            if not live:
                mirror.busy = ""
            if not entry.is_posted or not same_name(entry.name, name):
                self._place(entry)  # changed meanwhile; it syncs again when settled
                return
            mirror.uuid, mirror.automatic = subject.uuid, entry.automatic
            mine = [r.name for r in subject.my_identifications]
            automatic = entry.status == status.IDENTIFIED and not asked
            if live:
                self._replace(mirror, target)
                if target is None:
                    self._tell(f"{problem}, so your ID on {mirror.where} is being removed.")
                return
            if any(same_name(n, name) for n in mine):
                mirror.status, mirror.note = status.ALREADY, ""
                if not self.store.known_ids(mirror.source, mirror.account, [mirror.obs_id]):
                    self._save(mirror, status=status.ALREADY)
            elif target is None:
                mirror.note = f"not identified: {problem}"
            elif mine and automatic:
                mirror.note = f"not identified: you called it {mine[0]} there"
            else:
                self._post(mirror, target, status.IDENTIFIED if automatic else status.APPROVED)
                return
            self._place(entry)
            self._redraw(entry)

        def lost(exc: Exception) -> None:
            if ticket != mirror.ticket:
                return
            if not live:
                mirror.busy = ""
            mirror.note = f"not {'changed' if live else 'identified'}: {exc}"
            self._place(entry)
            self._redraw(entry)

        self._run(self.reads, find, found, lost)

    def _linked_text(self, entry: _Entry) -> str:
        """One line about the linked record, or nothing if there is nothing to say."""
        if not entry.linked_id or not self.other_account:
            return ""
        mirror = entry.mirror
        label = f"{SOURCE_LABELS[self.other_source]} #{entry.linked_id}"
        if mirror is None:
            return f"{label}: not identified yet" if entry.is_posted and entry.posted_at else ""
        if mirror.busy:
            return f"{label}: {mirror.busy}"
        if mirror.is_posted:
            other = "" if same_name(mirror.name, entry.name) else f" as {mirror.name}"
            return f"{label}: identified{other}" + (f" ({mirror.note})" if mirror.note else "")
        return f"{label}: {mirror.note or _STATUS_TEXT.get(mirror.status, '')}"

    # -- what the user can do -------------------------------------------------------

    def _tell(self, text: str) -> None:
        self.statusBar().showMessage(text, 20000)

    def _account_ok(self) -> bool:
        if not self.on_inat:
            return self.namer is not None
        allowed, reason = self.manager.can_dispatch_for_account(self.account)
        if not allowed:
            self._tell(reason)
        return allowed

    def _account_changed(self) -> None:
        allowed, reason = self.manager.can_dispatch_for_account(self.account)
        if not allowed and self.automatic and not self.paused:
            self._pause(reason)

    def _approve(self) -> None:
        entry = self.current
        if self._just_moved_on() or entry is None or not entry.prepared or not self.approve_button.isEnabled():
            return
        target = entry.prepared.target
        if target is not None:
            self._apply(entry, target)

    def _apply(self, entry: _Entry, target: Target) -> None:
        """Use a name the user picked, whatever was there before."""
        if not self._account_ok():
            return
        if entry.is_posted:
            self._replace(entry, target)
        elif not entry.busy:
            entry.automatic = False
            self._post(entry, target, status.APPROVED)
        self._changed()

    def _choose(self) -> None:
        entry = self.current
        if entry is None or not entry.prepared or not self.choose_button.isEnabled():
            return
        was_running = self.automatic and not self.paused
        self._look_away()
        dialog = ChooseNameDialog(
            self.config.source,
            obs_id=entry.obs_id,
            replaces=entry.name if entry.is_posted else "",
            client=self.client,
            taxonomy=self.taxonomy,
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            if was_running:
                self._resume()
            return
        target = dialog.target()
        if target is not None:
            self._apply(entry, target)
        else:
            self._use_name(entry, dialog.typed_name())

    def _use_name(self, entry: _Entry, name: str) -> None:
        """Look a name up on the site, then use it."""
        if self._just_moved_on():
            return
        self._look_away()
        self._tell(f"Looking up {name}…")

        def found(result: tuple[Target | None, str]) -> None:
            target, problem = result
            if target is None:
                self._tell(problem)
            else:
                self.statusBar().clearMessage()
                self._apply(entry, target)

        self._run(
            self.reads,
            lambda: self.engine.site.resolve(name, entry.prepared.subject, self.cancelled.is_set),
            found,
            lambda exc: self._tell(f"The name lookup failed: {exc}"),
        )

    def _skip(self) -> None:
        entry = self.current
        if self._just_moved_on() or entry is None or not self.skip_button.isEnabled():
            return
        entry.status, entry.note = status.SKIPPED, ""
        self._save(entry, status=status.SKIPPED)
        self._place(entry)
        self._redraw(entry)
        self._changed()

    def _delete(self) -> None:
        entry = self.current
        if entry is None or not self.delete_button.isEnabled() or not self._account_ok():
            return
        was_running = self.automatic and not self.paused
        self._look_away()
        recent = not entry.posted_at or time.time() - entry.posted_at < DELETE_WITHIN_SECONDS
        verb = "Delete" if recent else "Withdraw"
        answer = QMessageBox.question(
            self,
            f"{verb} ID",
            f"{verb} your ID of {entry.name} on #{entry.obs_id} without adding another?"
            + (
                f" Your ID on {entry.mirror.where} goes too."
                if entry.mirror and entry.mirror.is_posted
                else ""
            ),
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._replace(entry, None)
            self._changed()
        elif was_running:
            self._resume()

    def _open(self) -> None:
        if self.current:
            self._look_away()
            open_external_url_silently(self._url(self.current.obs_id))

    def _url(self, obs_id: int) -> str:
        return (
            f"https://www.inaturalist.org/observations/{obs_id}"
            if self.on_inat
            else f"https://mushroomobserver.org/{obs_id}"
        )

    # -- the lists ---------------------------------------------------------------------

    def _item_clicked(self, item: QListWidgetItem) -> None:
        entry = self.entries.get(item.data(Qt.ItemDataRole.UserRole))
        if entry is None:
            return
        self._look_away()
        if entry.prepared is not None:
            self._show(entry)
            return
        if self.engine is None:
            self._tell("Still starting. Try again in a moment.")
            return
        self.opening = entry.obs_id
        self._tell(f"Loading #{entry.obs_id}…")

        def opened(prepared: Prepared) -> None:
            self._attach(entry, prepared)
            if entry.status == status.NEEDS_REVIEW:
                entry.score = prepared.assessment.score
                entry.name = prepared.assessment.dna_name or entry.name
                self._save(entry, score=entry.score, evidence=prepared.evidence())
                self._place(entry)
            if self.opening == entry.obs_id:
                self.statusBar().clearMessage()
                self._show(entry)

        def missing(exc: Exception) -> None:
            entry.note = str(exc)
            self._place(entry)
            if self.opening == entry.obs_id:
                # Show what is left of it, so it can still be skipped.
                self.current = entry
                self.score.setText("–")
                self.title.setText(html.escape(f"#{entry.obs_id}: {exc}"))
                self.info.clear()
                self.strip.clear()
                self.panel.show_no_photo()
                self._refresh_buttons()

        self._run(
            self.reads,
            lambda: self.engine.reopen(entry.row, self.cancelled.is_set),
            opened,
            missing,
        )

    def _place(self, entry: _Entry) -> None:
        """Put the entry in the list its status belongs to, newest on top."""
        entry = entry.parent or entry
        wanted = (
            self.review_list
            if entry.status == status.NEEDS_REVIEW
            else self.done_list
        )
        item = self.items.get(entry.obs_id)
        if item is None or item.listWidget() is not wanted:
            if item is not None:
                old = item.listWidget()
                old.takeItem(old.row(item))
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, entry.obs_id)
            self.items[entry.obs_id] = item
            # Reviews are taken in the order they arrived; the latest ID comes first.
            wanted.insertItem(wanted.count() if wanted is self.review_list else 0, item)
        score = "–" if entry.score is None else str(entry.score)
        state = entry.busy or _STATUS_TEXT.get(entry.status, entry.status)
        text = f"{score}  {entry.name or 'No name'}\n#{entry.obs_id} · {state}"
        if entry.note:
            text += f"\n{entry.note}"
        if linked := self._linked_text(entry):
            text += f"\n{linked}"
        item.setText(text)
        item.setForeground(QColor(self._color(entry)))
        item.setToolTip(text)
        self._refresh_titles()

    def _color(self, entry: _Entry) -> str:
        if entry.note and not entry.busy:
            return AMBER
        if entry.is_posted and entry.mirror and entry.mirror.note and not entry.mirror.busy:
            return AMBER
        if entry.is_posted:
            return AMBER if entry.busy else GREEN
        if entry.status == status.NEEDS_REVIEW:
            return AMBER if (entry.score or 0) >= 50 else RED
        return "#9e9e9e"

    def _refresh_titles(self) -> None:
        self.review_title.setText(f"<b>Needs your review ({self.review_list.count()})</b>")
        self.done_title.setText(f"<b>Identifications ({self.done_list.count()})</b>")
        text = f"{self.auto_done} of {self.auto_goal}" if self.automatic else ""
        extras = []
        if self.passed:
            extras.append(f"{self.passed} passed over")
        if self.failed:
            extras.append(f"{self.failed} failed")
        self.counter.setText("  ·  ".join([t for t in (text, *extras) if t]))

    def _progress(self, text: str) -> None:
        if not self.closed and not self.paused:
            self.activity.setText(text)

    def _passed_over(self, obs_id: int, outcome: str, why: str) -> None:
        if self.closed:
            return
        if outcome == "failed":
            self.failed += 1  # not on the reviewed list, so a later run tries again
        else:
            self.passed += 1
        self.statusBar().showMessage(f"#{obs_id} passed over: {why}", 15000)
        self._refresh_titles()

    def _usage(self, text: str) -> None:
        if text and not self.closed:
            self.usage_label.setText(text)

    # -- the observation ---------------------------------------------------------------------

    def _show(self, entry: _Entry) -> None:
        if entry.prepared is None:
            item = self.items.get(entry.obs_id)
            if item is not None:
                self._item_clicked(item)
            return
        changed = self.current is not entry
        self.current = entry
        self.opening = 0
        item = self.items.get(entry.obs_id)
        for widget in (self.review_list, self.done_list):
            widget.clearSelection()
        if item is not None:
            item.listWidget().setCurrentItem(item)
        self._redraw(entry)
        if not changed:
            return
        self.shown_at = time.monotonic()
        self._images.clear()
        self._wanted.clear()
        self.strip.clear()
        photos = self._current_photos()
        for index, photo in enumerate(photos):
            site = "" if photo.source == self.config.source else {SOURCE_MO: "MO ", SOURCE_INAT: "iNat "}[photo.source]
            thumb = QListWidgetItem(f"{site}{index + 1}")
            self.strip.addItem(thumb)
            self._request_photo(photo, "thumb")
        self.strip.setVisible(len(photos) > 1)
        if photos:
            self.photo_index = -1
            self._show_photo(0)
        else:
            self.panel.show_no_photo()

    def _redraw(self, entry: _Entry) -> None:
        entry = entry.parent or entry
        if entry is not self.current or entry.prepared is None:
            return
        subject = entry.prepared.subject
        linked = self._linked_text(entry)
        score = entry.score if entry.score is not None else entry.prepared.assessment.score
        color = GREEN if score >= self.cutoff.value() else AMBER if score >= 50 else RED
        self.score.setText(str(score))
        self.score.setStyleSheet(f"QLabel {{ color: {color}; }}")
        name = entry.name or "No name for this barcode"
        state = entry.busy or _STATUS_TEXT.get(entry.status, "")
        if entry.busy and entry.is_posted and entry.automatic:
            state = "Identifying automatically…"
        details = " · ".join(
            html.escape(t)
            for t in (f"#{subject.obs_id}", subject.observer, subject.observed_on, subject.place)
            if t
        )
        self.title.setText(
            f"<span style='font-size:x-large'><b>{html.escape(name)}</b></span> "
            f"<span style='color:{self._color(entry)}'>{html.escape(state)}</span>"
            + (f"<br><span style='color:{AMBER}'>{html.escape(entry.note)}</span>" if entry.note else "")
            + f"<br>Now: {html.escape(subject.current_name)}<br>{details}"
            + (f"<br>{html.escape(linked)}" if linked else "")
        )
        self.info.setHtml(self._info_html(entry))
        self._refresh_names(entry)
        self._refresh_buttons()

    def _refresh_names(self, entry: _Entry) -> None:
        while self.names_row.count():
            widget = self.names_row.takeAt(0).widget()
            if widget is not None:
                widget.deleteLater()
        prepared = entry.prepared
        chances = {name_key(n): c for n, c in vision_names(prepared.vision, "species")}
        used = {name_key(entry.name)} if entry.is_posted else set()
        if not entry.is_posted and prepared.target is not None:
            used.add(name_key(prepared.target.name))
        for name in suggested_names(prepared.dna, prepared.vision):
            if name_key(name) in used:
                continue
            chance = chances.get(name_key(name))
            button = self._button(
                f"{name} · {chance:.0%}" if chance is not None else f"{name} · DNA",
                partial(self._use_name, entry, name),
            )
            button.setToolTip(f"Identify it as {name} instead")
            button.setEnabled(self.engine is not None)
            self.names_row.addWidget(button)
        self.names_row.addStretch(1)

    def _refresh_buttons(self) -> None:
        entry = self.current
        prepared = entry.prepared if entry else None
        target = prepared.target if prepared else None
        open_case = bool(entry and prepared and not entry.is_posted and not entry.busy)
        self.approve_button.setEnabled(open_case and target is not None)
        self.approve_button.setText(
            f"{'Disagree: ' if target.disagreement else 'Identify as '}{target.name} (Enter)"
            if target is not None and open_case
            else "Identify (Enter)"
        )
        self.approve_button.setStyleSheet(
            "QPushButton:enabled { background: #20695e; color: white; font-weight: bold; }"
        )
        self.choose_button.setEnabled(bool(prepared) and not (entry and entry.undo_id))
        self.skip_button.setEnabled(bool(entry and entry.status == status.NEEDS_REVIEW and not entry.busy))
        self.delete_button.setEnabled(bool(entry and entry.is_posted and not entry.undo_id))
        self.open_button.setEnabled(entry is not None)
        self.link_button.setVisible(bool(entry and self._can_link(entry)))
        self.link_button.setText(f"Identify on {SOURCE_LABELS[self.other_source]} too (L)")
        self.run_button.setEnabled(self.engine is not None)
        if not self.automatic:
            self.run_button.setText(f"Identify {self.config.auto_count or 25} more (Space)")
        else:
            self.run_button.setText("Continue (Space)" if self.paused else "Pause (Space)")
        self._refresh_titles()

    def _info_html(self, entry: _Entry) -> str:
        prepared = entry.prepared
        assessment, dna, subject = prepared.assessment, prepared.dna, prepared.subject
        esc = html.escape
        parts = []
        if assessment.review_reasons and entry.status == status.NEEDS_REVIEW:
            reasons = "".join(f"<li>{esc(r)}</li>" for r in assessment.review_reasons)
            parts.append(f"<h3 style='color:{AMBER}'>Why it needs you</h3><ul>{reasons}</ul>")
        rows = "".join(
            f"<tr><td align='right'><b>{line.points:+d}</b>&nbsp;</td><td>{esc(line.label)}</td></tr>"
            for line in assessment.lines
        )
        parts.append(f"<h3>Score {assessment.score}</h3><table>{rows}</table>")

        best = dna_best(dna)
        parts.append("<h3>DNA barcode</h3>")
        if best.get("name"):
            label = "" if dna.get("status") == "named" else "Closest: "
            parts.append(
                f"<p>{label}<b>{esc(str(best['name']))}</b><br>"
                f"{float(best.get('identity') or 0):.2f}% match · "
                f"{int(best.get('votes') or 0)} of {int(dna.get('total') or best.get('votes') or 0)} "
                f"close specimens · {int(dna.get('length') or 0)} bases · "
                f"{'ITS confirmed' if dna.get('its') else 'ITS not confirmed'}</p>"
            )
            others = [n for n in dna.get("others") or () if n.get("name") != best.get("name")]
            if others:
                parts.append(
                    "<p>Also matched: "
                    + ", ".join(
                        f"{esc(str(n.get('name')))} ({float(n.get('identity') or 0):.1f}%, {int(n.get('votes') or 0)})"
                        for n in others[:4]
                    )
                    + "</p>"
                )
        else:
            parts.append("<p>No match in MycoMap.</p>")

        parts.append("<h3>MycoMap Vision</h3>")
        parts.append(_vision_html(prepared.vision, assessment.dna_name))
        parts.append(f"<h3>Identifications and comments ({len(subject.remarks)})</h3>")
        parts.append(_remarks_html(subject.remarks, assessment.flagged))
        linked = prepared.linked
        if linked is not None:
            there = linked.subject
            same = "Vision sees the same fungus there" if linked.same else "Vision doesn’t see the same fungus there"
            parts.append(
                f"<h3>Linked: <a href='{esc(there.url)}'>{SOURCE_LABELS[there.source]} #{there.obs_id}</a></h3>"
                f"<p style='color:{GREEN if linked.same else RED}'>{same}.</p>"
                f"<p>Now: {esc(there.current_name)} · {esc(there.observed_on)}</p>"
                + _vision_html(linked.vision, assessment.dna_name)
                + _remarks_html(there.remarks, assessment.linked_flagged)
            )
        elif len(subject.linked) > 1:
            parts.append("<p>It links to several records on the other site, so none is identified.</p>")
        if subject.description:
            text = esc(subject.description[:1500]).replace("\n", "<br>")
            parts.append(f"<h3>Notes</h3><p>{text}</p>")
        parts.append(f"<p><a href='{esc(subject.url)}'>{esc(subject.url)}</a></p>")
        return "".join(parts)

    # -- photos ------------------------------------------------------------------------------------

    def _photo_bytes(self, photo: Photo, kind: str) -> tuple[bytes, str]:
        """Read a photo from the disk cache or its site, trying smaller sizes."""
        urls = list(photo.urls)
        if kind == "thumb":
            small = [u for u in urls if u[0] in {"medium", "small", "mo-640"}]
            urls = small or urls[-1:]
        error: Exception | None = None
        for size, url in urls:
            data = self.cache.get(photo.photo_id, size)
            if data is None:
                try:
                    site = self.engine.site
                    if photo.source != site.source:
                        site = self.engine.other
                    data = site.fetch_photo(url, self.cancelled.is_set)
                except Exception as exc:
                    error = exc
                    if self.cancelled.is_set():
                        break
                    continue
                self.cache.put(photo.photo_id, size, data, _detect_image_ext(data))
            return data, size
        raise error or FileNotFoundError("No photo address")

    def _request_photo(self, photo: Photo, kind: str) -> None:
        key = (photo.key, kind)
        if key in self._images or key in self._wanted:
            return
        self._wanted.add(key)

        def work() -> None:
            image, size = QImage(), ""
            # A photo of an observation that has scrolled by isn't worth fetching.
            if key in self._wanted and not self.cancelled.is_set():
                try:
                    data, size = self._photo_bytes(photo, kind)
                    image = QImage.fromData(data)
                    if image.isNull():
                        self.cache.remove(photo.photo_id, size)
                    elif kind == "thumb":
                        image = image.scaled(
                            _THUMB * 2, _THUMB * 2,
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                except Exception as exc:
                    log.debug("Photo %s failed: %s", photo.photo_id, type(exc).__name__)
            self.signals.photo.emit(photo.key, kind, image, size)

        self.photos.start(work, 1 if kind == "full" else 0)

    def _photo_loaded(self, photo_id: int, kind: str, image: QImage, size: str) -> None:
        key = (photo_id, kind)
        if self.closed or key not in self._wanted:
            return
        self._wanted.discard(key)
        photos = self._current_photos()
        index = next((i for i, p in enumerate(photos) if p.key == photo_id), -1)
        if index < 0:
            return
        if not image.isNull():
            self._images[key] = (image, size)
        if kind == "thumb":
            if not image.isNull():
                self.strip.item(index).setIcon(QIcon(QPixmap.fromImage(image)))
        elif index == self.photo_index:
            if image.isNull():
                self.panel.show_failure(photo_id, ImageFailure(photo_id, ()))
            else:
                self.panel.set_photo(photo_id, QPixmap.fromImage(image), size)

    def _current_photos(self) -> tuple[Photo, ...]:
        """The observation's own, then the linked record's to compare with."""
        prepared = self.current.prepared if self.current else None
        if prepared is None:
            return ()
        return prepared.subject.photos + (prepared.linked.subject.photos if prepared.linked else ())

    def _show_photo(self, index: int) -> None:
        photos = self._current_photos()
        if not photos:
            return
        index %= len(photos)
        if index == self.photo_index:
            return
        self.photo_index = index
        photo = photos[index]
        self.strip.setCurrentRow(index)
        self.panel.begin_photo(photo.key)
        loaded = self._images.get((photo.key, "full"))
        if loaded:
            self.panel.set_photo(photo.key, QPixmap.fromImage(loaded[0]), loaded[1])
        else:
            self.panel.show_loading(photo.key)
            self._request_photo(photo, "full")

    def _retry_photo(self) -> None:
        photos = self._current_photos()
        if 0 <= self.photo_index < len(photos):
            self.panel.show_retrying(photos[self.photo_index].key)
            self._request_photo(photos[self.photo_index], "full")

    # -- sound and closing ---------------------------------------------------------------------------

    def _chime(self) -> None:
        try:
            from PySide6.QtMultimedia import QSoundEffect

            path = Path(self.settings.cache_dir) / "dna_vision_done.wav"
            if not path.exists():
                write_chime(path)
            self._sound = QSoundEffect(self)
            self._sound.setSource(QUrl.fromLocalFile(str(path)))
            self._sound.setVolume(0.7)
            self._sound.play()
        except Exception:
            log.debug("No sound effect", exc_info=True)
            QApplication.beep()

    def close_for_shutdown(self) -> None:
        self.close()
        # A Mushroom Observer write in progress reads its result back; let it finish,
        # or the ID it made could not be corrected later.
        if self.mo_client is not None:
            self.writes.waitForDone(20000)

    def closeEvent(self, event) -> None:
        self.closed = True
        self.cancelled.set()
        self._wanted.clear()
        for pool in (self.reads, self.photos, self.writes):
            retire_pool(pool)
        for entry in tuple(self.unsent):  # dropped with the pool's queue
            self._save(entry, status=status.NEEDS_REVIEW, write_ref={})
        super().closeEvent(event)


def _vision_html(vision: dict[str, Any], dna_name: str) -> str:
    key = name_key(dna_name)
    rows = "".join(
        f"<tr><td align='right'>{chance:.0%}&nbsp;</td><td>"
        + (f"<b style='color:{GREEN}'>{html.escape(name)}</b>" if name_key(name) == key else html.escape(name))
        + "</td></tr>"
        for name, chance in vision_names(vision, "species")[:5]
    )
    return f"<table>{rows}</table>" if rows else "<p>No names.</p>"


def _remarks_html(remarks: tuple[Remark, ...], flagged: frozenset[int]) -> str:
    """Newest first, with the ones that count against the barcode in red."""
    parts = []
    for index, remark in reversed(list(enumerate(remarks))):
        who = html.escape(remark.login or "?") + (" (you)" if remark.is_mine else "")
        style = f"color:{RED}" if index in flagged else ""
        head = f"<b>{who}</b> <span style='color:#999'>{html.escape(remark.when[:10])}</span>"
        if remark.is_identification:
            name = html.escape(remark.name)
            head += f": {name if remark.current else f'<s>{name}</s>'}"
        body = html.escape(remark.body).replace("\n", "<br>")
        parts.append(f"<p style='{style}'>{head}{'<br>' + body if body else ''}</p>")
    return "".join(parts)


def write_chime(path: Path) -> None:
    """Two rising notes, about half a second."""
    rate = 44100
    frames = bytearray()
    for note, seconds in ((659.25, 0.16), (987.77, 0.42)):
        count = int(rate * seconds)
        for i in range(count):
            level = math.sin(2 * math.pi * note * i / rate) * math.exp(-4.5 * i / count)
            frames += struct.pack("<h", int(level * 15000 * min(1.0, i / 200)))
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(bytes(frames))
