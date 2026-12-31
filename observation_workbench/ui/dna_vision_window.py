"""DNA + Vision ID: identify barcoded observations while the user watches.

Workers prepare observations ahead of time, also while the run is paused or the user is
reviewing, but they never post. Only the observation on screen is identified, on both
sites at once when it has a linked record, and the next one appears when that is
confirmed: posting takes a second or two, which is the time to look at it. Pressing a key
or clicking an earlier entry pauses the run. An ID that can't be posted stops it until the
user decides what to do.
"""

from __future__ import annotations

import html
import json
import logging
import math
import struct
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QIcon, QImage, QKeySequence, QPalette, QPixmap, QShortcut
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
    QSplitter,
    QStyledItemDelegate,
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
    could_be_automatic,
    dna_best,
    name_key,
    same_name,
    suggested_names,
    vision_names,
)
from observation_workbench.services.dna_vision_engine import (
    AUTO_REASON,
    DELETE_WITHIN_SECONDS,
    MANUAL_REASON,
    DNAVisionEngine,
    EngineEvents,
    EngineStopped,
    INatSite,
    MONamer,
    MOAlreadyNamed,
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
_WORKERS = 3  # observations being prepared at once
_AHEAD = 10  # observations ready to post before the workers rest
# Prepared while nobody is running anything; keeps an idle window from using up Vision.
_IDLE_AHEAD = 20
# A Vision request can take minutes and the first download longer; neither may hold up
# quitting the app. An unfinished download is discarded and starts over.
_ENGINE_POOL = _DaemonTaskPool("dna-vision", max_workers=_WORKERS + 1)
_VERIFY_DELAY_MS = 2000
_MAX_VERIFICATIONS = 8
_STALE_SECONDS = 30 * 60  # a prepared one this old is judged again
_SNAPSHOT_SECONDS = 10 * 60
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


class _RowDelegate(QStyledItemDelegate):
    """Sets the list's entries, which run to several lines, apart from each other."""

    PADDING = 5  # above and below the text

    def sizeHint(self, option, index) -> QSize:
        return super().sizeHint(option, index) + QSize(0, 2 * self.PADDING)

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)
        line = option.palette.color(QPalette.ColorRole.Text)
        line.setAlpha(60)  # faint on light and dark themes alike
        painter.save()
        painter.setPen(line)
        painter.drawLine(option.rect.bottomLeft(), option.rect.bottomRight())
        painter.restore()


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
    looking_up: bool = False  # and whether it is still under way
    goal: str = ""  # the name a linked record is getting, until that fails
    written: bool = False  # something was sent, so the record as read is out of date
    # Why the last write failed, and how to have another go.
    error: str = ""
    retry: Callable[[], None] | None = None
    loading: bool = False
    retry_post: Callable[[], None] | None = None

    @property
    def under_way(self) -> bool:
        """Something is being, or about to be, sent for this one or its linked record."""
        return any(e.busy or e.looking_up for e in (self, self.mirror) if e is not None)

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
        self.ready: deque[Prepared] = deque()  # prepared and good enough to post
        self.again: set[int] = set()  # waiting for review, and being judged again
        self.posting: _Entry | None = None  # on screen, its IDs under way
        self.problems: list[_Entry] = []  # failed posts that the user must settle
        self.exhausted = False
        self.blocked = ""  # why the workers can't go on
        self.look_ahead = config.auto_count > 0
        self.idle_budget = _IDLE_AHEAD
        self.idle = False  # everything is reviewed; show whatever comes next
        self.automatic = config.auto_count > 0
        self.paused = False
        self.resume_after_change = False
        self.auto_done = 0
        self.auto_goal = config.auto_count
        self.working = 0  # observations being prepared
        self.opening = 0
        self.passed = 0
        self.failed = 0
        self.photo_index = 0
        self.shown_at = 0.0
        self.looking: object | None = None  # the name lookup whose answer is still wanted
        self.unsent: set[_Entry] = set()  # Mushroom Observer IDs still waiting their turn
        self.closed = False
        self.cancelled = threading.Event()
        self._jobs: set[_JobSignals] = set()
        self._sound: Any = None

        self.pool = _ENGINE_POOL  # the engine and barcode updates
        # Unparented and retired on close, so closing never waits for the network.
        self.reads = QThreadPool()  # reopening entries, looking up names
        self.reads.setMaxThreadCount(3)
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
        self.score.setToolTip(
            "How sure we are that the barcode's name belongs here (0–100).\n"
            "Green: it qualifies for an automatic ID, whatever the number."
        )
        head.addWidget(self.score)
        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.RichText)
        self.title.setWordWrap(True)
        head.addWidget(self.title, 1)
        self.alert_box = QWidget()
        self.alert_box.setObjectName("dnaVisionAlert")
        self.alert_box.setStyleSheet(
            "QWidget#dnaVisionAlert { background: #7f1d1d; border-radius: 4px; }"
            "QWidget#dnaVisionAlert QLabel { color: white; font-weight: bold; }"
        )
        alert = QHBoxLayout(self.alert_box)
        self.alert_text = QLabel()
        self.alert_text.setTextFormat(Qt.TextFormat.PlainText)
        self.alert_text.setWordWrap(True)
        alert.addWidget(self.alert_text, 1)
        alert.addWidget(self._button("Try again (R)", self._try_again))
        alert.addWidget(self._button("Leave it (Esc)", self._leave))
        self.alert_box.hide()
        column.addWidget(self.alert_box)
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
        # Wide enough for most names on one line, whatever the font size.
        name = self.fontMetrics().horizontalAdvance("100  Pseudolyophyllum brunneoceraceum")
        split.setSizes([max(250, name + 40), 900, 400])

        for key, slot in (
            (Qt.Key.Key_Space, self._toggle_run),
            (Qt.Key.Key_Return, self._approve),
            (Qt.Key.Key_Enter, self._approve),
            (Qt.Key.Key_I, self._choose),
            (Qt.Key.Key_S, self._skip),
            (Qt.Key.Key_Delete, self._delete),
            (Qt.Key.Key_O, self._open),
            (Qt.Key.Key_L, self._identify_linked),
            (Qt.Key.Key_R, self._try_again),
            (Qt.Key.Key_Escape, self._leave),
            (Qt.Key.Key_Left, lambda: self._show_photo(self.photo_index - 1)),
            (Qt.Key.Key_Right, lambda: self._show_photo(self.photo_index + 1)),
        ):
            QShortcut(QKeySequence(key), self, activated=slot)
        self._refresh_buttons()

    def _just_moved_on(self) -> bool:
        """The window changed the observation as the user was reacting to the last one."""
        return time.monotonic() - self.shown_at < _SETTLE_SECONDS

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
        widget.setItemDelegate(_RowDelegate(widget))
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
        if not entry.on_inat:
            if (entry.is_posted and entry.posted_at is None) or self._pending(entry):
                self._unconfirmed(entry)
            elif entry.is_posted and (entry.write_ref or {}).get("removing"):
                entry.note = "taking it back wasn’t confirmed; check it on Mushroom Observer"
            return
        if not entry.is_posted:
            return
        ref = entry.write_ref or {}
        entry.action_id = int(ref.get("action_id") or 0)
        undo = self._journal(entry.obs_id, int(ref.get("undo_id") or 0))
        if undo and undo.get("state") == "confirmed":
            self._gone(entry)
            return
        if undo and undo.get("state") not in {"cancelled", "failed_terminal", "tracking_cancelled"}:
            entry.undo_id = int(ref["undo_id"])
            entry.note = "deleting it isn’t confirmed yet; see Pending actions"
            return
        if entry.posted_at is not None:
            return
        action = self._journal(entry.obs_id, entry.action_id) or {}
        state = action.get("state")
        entry.previous = ref.get("previous")
        if state == "confirmed":
            entry.posted_at = _sent_at(action)
            entry.previous, entry.write_ref = None, {"action_id": entry.action_id}
            self._save(entry, posted_at=entry.posted_at, write_ref=entry.write_ref)
        elif state in {"cancelled", "failed_terminal", None} and entry.previous:
            self._restore_previous(entry)
            entry.note = f"still {entry.name}: the new name wasn’t posted last time"
        elif state in {"cancelled", "failed_terminal", None}:
            entry.status, entry.note = status.NEEDS_REVIEW, "it wasn’t posted last time"
            self._save(entry, status=entry.status, write_ref={})
        else:
            entry.note = "not confirmed yet; see Pending actions"

    def _restore_previous(self, entry: _Entry) -> None:
        """The replacement failed, so the older ID still stands."""
        old, entry.previous = entry.previous or {}, None
        for key, value in old.items():
            setattr(entry, key, value)
        entry.action_id = int((entry.write_ref or {}).get("action_id") or 0)
        self._save(entry, **old)

    def _gone(self, entry: _Entry, note: str = "") -> None:
        """The ID was taken back, and nothing takes its place now."""
        replacing = (entry.write_ref or {}).get("replacing")
        if replacing:
            note = "your old ID was deleted, but the window closed before a new one was posted"
        entry.status = status.NEEDS_REVIEW if replacing else status.REMOVED
        entry.note, entry.posted_at, entry.action_id, entry.write_ref = note, None, 0, {}
        self._save(entry, status=entry.status, write_ref={}, posted_at=None)

    @staticmethod
    def _pending(entry: _Entry) -> dict[str, Any]:
        """What to keep in ``write_ref`` about a Mushroom Observer write that may have
        gone through: what it was, and what was there before it."""
        pending = (entry.write_ref or {}).get("pending")
        return {"pending": pending} if pending else {}

    @staticmethod
    def _in_doubt(entry: _Entry) -> bool:
        """Whether its name is still there isn't known, so asking for the same name again
        is a real request."""
        if entry.busy:
            return False
        if entry.on_inat:  # left over from an earlier session
            return bool(entry.undo_id) or entry.posted_at is None
        return bool((entry.write_ref or {}).get("removing")) or entry.posted_at is None

    def _unconfirmed(self, entry: _Entry) -> None:
        """It may or may not be on Mushroom Observer, so it is the user's to settle."""
        entry.status = status.NEEDS_REVIEW
        entry.note = "not confirmed; check it on Mushroom Observer"
        if entry.parent is None:
            self._save(entry, status=entry.status)
        # A linked record's row stays, which keeps it out of runs on that site.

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
            self._recheck_waiting()
            self._advance()
        else:
            self._finish_run("")

    # -- the automatic run ----------------------------------------------------

    def _untouched(self, entry: _Entry) -> bool:
        """It waits for review only because of how it was judged. Nothing was tried that
        failed or that the user took back, and the user isn't busy with it."""
        return (
            entry.status == status.NEEDS_REVIEW
            and not (entry.busy or entry.note or entry.error or entry.written)
            and not entry.write_ref
            and entry.mirror is None
            and not (self.looking is not None and entry is self.current)
        )

    def _usable(self, prepared: Prepared) -> bool:
        """False once the user has dealt with it themselves."""
        entry = self.entries.get(prepared.obs_id)
        return entry is None or self._untouched(entry)

    def _recheck_waiting(self) -> None:
        """Judge again what was set aside but looks good enough now, before looking for
        new observations. The rules may have changed, or a doubt been cleared up."""
        coming = self.again | {p.obs_id for p in self.ready}
        ids = []
        for entry in self._waiting():
            if entry.obs_id in coming or not self._untouched(entry):
                continue
            if entry.prepared is not None:
                good = entry.prepared.assessment.automatic
            else:
                good = entry.row is not None and could_be_automatic(
                    entry.row.evidence.get("dna") or {},
                    self.store.vision_answer(entry.source, entry.obs_id) or {},
                )
            if good:
                ids.append(entry.obs_id)
        if ids:
            self.again.update(ids)
            self.engine.recheck(ids)
            self.exhausted = False

    def _next_ready(self) -> Prepared | None:
        """Those from the review list go before new ones."""
        for index, prepared in enumerate(self.ready):
            if prepared.obs_id in self.entries:
                del self.ready[index]
                return prepared
        if self.ready and not (self.again and self.working):
            return self.ready.popleft()
        return None

    def _fill(self) -> None:
        """Keep the workers busy preparing observations. They never post."""
        if self.closed or self.engine is None or not self.look_ahead:
            return
        running = self.automatic and not self.paused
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

        self.ready = deque(p for p in self.ready if self._usable(p))

        def ahead() -> int:
            # New ones that are ready mustn't keep those from the review list waiting.
            if self.again:
                return sum(p.obs_id in self.entries for p in self.ready)
            return len(self.ready)

        while (
            not self.exhausted
            and not self.blocked
            and self.working < _WORKERS
            and ahead() + self.working < _AHEAD
            and (running or self.idle_budget > 0)
        ):
            if not running:
                self.idle_budget -= 1
            self.working += 1
            self._run(self.pool, work, self._prepared, self._preparing_failed)

    def _advance(self) -> None:
        """Show and post the next one, once the one on screen is done."""
        self._fill()
        if self.closed or not self.automatic or self.paused or self.posting is not None:
            return
        if self.auto_done >= self.auto_goal:
            count = f"{self.auto_done} observation" + ("" if self.auto_done == 1 else "s")
            self._finish_run(f"{count} identified automatically.")
            return
        while (prepared := self._next_ready()) is not None:
            if not self._usable(prepared):
                continue
            if time.monotonic() - prepared.made_at > _STALE_SECONDS:
                self.exhausted = False
                if prepared.obs_id in self.entries:
                    self.again.add(prepared.obs_id)
                self.engine.requeue(prepared.obs_id)
            else:
                self._accept(prepared)
                return
        self._fill()
        if self.working:
            self.activity.setText("Preparing the next one…")
        elif self.blocked:
            self._pause(f"Stopped: {self.blocked}")
            self._alarm()
        elif self.exhausted:
            self._finish_run("No more barcoded observations to look at.")

    def _known_name(self, name: str) -> bool:
        wanted = name_key(name)
        return any(
            wanted in (name_key(match.scientific_name), name_key(match.matched_name))
            for match in self.taxonomy.search(name, limit=5)
        )

    def _prepared(self, prepared: Prepared | None) -> None:
        self.working -= 1
        if prepared is not None:
            self.again.discard(prepared.obs_id)
        if prepared is None:
            self.exhausted = True
        elif not self._usable(prepared):
            pass  # the user got to it first
        elif prepared.assessment.automatic:
            self.ready.append(prepared)
            for photo in self._all_photos(prepared):
                self._warm_photo(photo)
        else:
            self._set_aside(prepared)
        self._refresh_titles()
        self._advance()

    def _preparing_failed(self, exc: Exception) -> None:
        self.working -= 1
        if not isinstance(exc, EngineStopped):
            # What is ready can still be posted; the run stops when it runs out.
            self.blocked = str(exc)
            self._tell(f"Preparing stopped: {exc}")
        self._advance()

    def _new_entry(self, prepared: Prepared) -> _Entry:
        """Saved before anything is posted, so a crash loses nothing."""
        target = prepared.target
        entry = self.entries.get(prepared.obs_id)
        if entry is None:
            entry = _Entry(
                prepared.obs_id,
                status.NEEDS_REVIEW,
                source=self.config.source,
                account=self.account,
            )
        entry.name = prepared.assessment.dna_name
        entry.taxon_id = target.taxon_id if target else 0
        entry.score = prepared.assessment.score
        self._attach(entry, prepared)
        self.entries[entry.obs_id] = entry
        self._save(
            entry,
            status=entry.status,
            name=entry.name,
            taxon_id=entry.taxon_id,
            score=entry.score,
            evidence=prepared.evidence(),
        )
        return entry

    def _accept(self, prepared: Prepared) -> None:
        entry = self._new_entry(prepared)
        self.auto_done += 1
        entry.automatic = True
        self.posting = entry
        self.activity.setText("Identifying…")
        self._show(entry, unasked=True)
        self._post(entry, prepared.target, status.IDENTIFIED)
        self._sync_linked(entry, entry.name)
        self._refresh_titles()
        self._fill()

    def _set_aside(self, prepared: Prepared) -> None:
        entry = self._new_entry(prepared)
        self._place(entry)
        self._redraw(entry)
        self._tell(f"#{entry.obs_id} set aside for you: {self._why(entry)}")
        for photo in self._all_photos(prepared):
            self._warm_photo(photo)
        if self.idle and not self.automatic:
            self.idle = False
            self.activity.setText(f"{len(self._waiting())} waiting for your review.")
            self._show(entry, unasked=True)

    def _posting_settled(self) -> None:
        """Both sites have answered for the one on screen."""
        entry = self.posting
        if self.closed or entry is None or entry.under_way:
            return
        self.posting = None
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
        return "the barcode and Vision don’t agree"

    def _finish_run(self, message: str) -> None:
        """Hand over to the user: play the sound and start on the review list."""
        ran = self.automatic
        self.automatic = self.paused = False
        self.idle_budget = _IDLE_AHEAD
        waiting = self._waiting()
        text = f"{len(waiting)} waiting for your review." if waiting else "Nothing is waiting for review."
        self.activity.setText(f"{message} {text}".strip())
        if ran and self.config.sound:
            self._chime()
            QApplication.alert(self)
        self._refresh_buttons()
        self.idle = not waiting
        if waiting:
            self._show(waiting[0])
        self._open_ahead()
        self._fill()

    def _open_ahead(self) -> None:
        """Load the next few from earlier sessions before the user gets to them."""
        for entry in self._waiting()[:4]:
            if entry.prepared is None and not entry.loading and not entry.note:
                self._load(entry)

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
            self.look_ahead = True
            if self.exhausted:
                self.exhausted = False
                self.engine.restart()
            self._recheck_waiting()
            self._resume()
        elif self.paused:
            self._resume()
        else:
            self._pause("Paused")

    def _pause(self, message: str) -> None:
        self.paused = True
        self.resume_after_change = False
        self.idle_budget = _IDLE_AHEAD
        self.activity.setText(message)
        self._refresh_buttons()

    def _resume(self) -> None:
        self.paused = self.resume_after_change = self.idle = False
        self.blocked = ""
        for entry in tuple(self.problems):  # going on is a decision too
            self._drop_problem(entry)
        self._redraw_current()
        # Another workflow's trouble can have revoked permission to send these.
        stalled = [
            e.undo_id or e.action_id
            for e in (*self.entries.values(), *self.mirrors.values())
            if e.busy and (e.undo_id or e.action_id)
        ]
        self.manager.request_dispatch_actions(
            i for i in stalled if not self.manager.is_dispatch_authorized(i)
        )
        self.activity.setText("Identifying…")
        self._refresh_buttons()
        if self.posting is None and self.current and self.current.under_way:
            self.posting = self.current  # see a change through before the next one
        self._advance()
        self._posting_settled()

    def _look_away(self) -> None:
        """The user wants to look at something: hold the run until they are done."""
        if self.automatic and not self.paused:
            self._pause("Paused while you look at this. Space continues.")
            self.resume_after_change = True

    def _changed(self) -> None:
        """The user dealt with what they stopped for."""
        if self.problems:
            self._show(self.problems[0])
            return
        if self.automatic:
            if self.resume_after_change:
                self._resume()
            return
        waiting = self._waiting()
        self.idle = not waiting
        if waiting:
            self._show(waiting[0])
            self._open_ahead()
        else:
            self.activity.setText("Everything is reviewed.")
        self.idle_budget = _IDLE_AHEAD
        self._fill()

    # -- when an ID can't be posted ----------------------------------------------

    def _problem(self, entry: _Entry, why: str, retry: Callable[[], None]) -> None:
        """Stop, sound the alarm and wait for the user."""
        main = entry.parent or entry
        entry.error, entry.retry = why, retry
        if main not in self.problems:
            self.problems.append(main)
        if self.automatic:
            running = not self.paused or self.resume_after_change
            self._pause("Stopped: an ID needs your attention.")
            self.resume_after_change = running
        self._show(self.problems[0], unasked=True)
        self._redraw_current()
        self._alarm()

    def _alarm(self) -> None:
        if self.config.sound:
            self._chime(alarm=True)
        QApplication.alert(self)

    @staticmethod
    def _failed(main: _Entry) -> list[_Entry]:
        return [e for e in (main, main.mirror) if e is not None and e.error]

    def _drop_problem(self, main: _Entry) -> list[Callable[[], None]]:
        """Clear the alert. Returns the ways to try again."""
        retries = []
        for entry in self._failed(main):
            if entry.retry is not None:
                retries.append(entry.retry)
            entry.error, entry.retry = "", None
        if main in self.problems:
            self.problems.remove(main)
        return retries

    def _try_again(self) -> None:
        main = self.current
        if main is None or main not in self.problems or not self._account_ok():
            return
        retries = self._drop_problem(main)
        if self.automatic and self.posting is None:
            self.posting = main  # the run goes on once this has worked
        for retry in retries:
            retry()
        self._redraw_current()
        self._after_problem()

    def _leave(self) -> None:
        """Go on without it. What wasn't posted stays on the review list."""
        main = self.current
        if main is None or main not in self.problems:
            return
        self._drop_problem(main)
        for entry in (main, main.mirror):
            if entry is None:
                continue
            if entry.on_inat and entry.busy:
                self.manager.cancel_unposted(entry.undo_id or entry.action_id)
            elif not entry.on_inat and not entry.busy and entry.is_posted and entry.posted_at is None:
                self._unconfirmed(entry)
                self._place(entry)
        self._redraw_current()
        self._after_problem()

    def _after_problem(self) -> None:
        if self.problems:
            self._show(self.problems[0], unasked=True)
        elif self.automatic:
            self._resume()
        elif not self.current or not self.current.busy:
            self._changed()

    def _redraw_current(self) -> None:
        if self.current is not None:
            self._redraw(self.current)

    # -- posting --------------------------------------------------------------

    def _save(self, entry: _Entry, **values: Any) -> None:
        """Also called from the worker that writes to Mushroom Observer."""
        if entry.parent is not None and "status" in values:
            unsettled = values.get("write_ref", entry.write_ref or {}).get("pending")
            if values["status"] == status.NEEDS_REVIEW and unsettled:
                values["status"] = status.LINKED  # something may be there, so keep track
            elif values["status"] == status.NEEDS_REVIEW:
                # Nothing was posted there, so a run on that site may look at it.
                self.store.forget_linked(entry.source, entry.account, entry.obs_id)
                return
            elif values["status"] in (*status.POSTED, status.REMOVED):
                if values["status"] == status.REMOVED:
                    values["name"] = ""
                values["status"] = status.LINKED
        elif values.get("status") == status.NEEDS_REVIEW and "evidence" not in values:
            # Something was tried and failed, or was taken back. Runs in later sessions
            # leave it to the user, too.
            values["write_ref"] = {**values.get("write_ref", entry.write_ref or {}), "tried": True}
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
        if not replaces_old:
            entry.previous = None
        elif entry.posted_at is not None or not entry.previous:
            # Trying an unconfirmed replacement again keeps the ID from before it.
            entry.previous = {
                "status": entry.status,
                "name": entry.name,
                "taxon_id": entry.taxon_id,
                "write_ref": entry.write_ref or {},
                "posted_at": entry.posted_at,
            }
        # The site's copy of the observation is only good until the first write.
        subject = self._subject_of(entry)
        snapshot = subject.snapshot if subject and not entry.written else None
        if snapshot and time.monotonic() - subject.read_at > _SNAPSHOT_SECONDS:
            snapshot = None
        entry.written = True
        entry.retry_post = partial(
            self._post, entry, target, outcome, plain=plain, replaces_old=replaces_old
        )
        entry.name, entry.taxon_id = target.name, target.taxon_id
        entry.status, entry.busy, entry.note = outcome, "posting…", ""
        entry.posted_at, entry.then, entry.undo_id, entry.checks = None, None, 0, 0
        if entry.on_inat:
            self._post_inat(entry, target, plain)
        else:
            entry.write_ref = self._pending(entry)
            self._save(entry, status=outcome, name=target.name, taxon_id=target.taxon_id,
                       write_ref=entry.write_ref, posted_at=None)
            self._mo_write(
                entry,
                partial(
                    self.namer.apply,
                    entry.obs_id,
                    target.taxon_id,
                    self.cancelled.is_set,
                    reason=AUTO_REASON if entry.automatic and outcome == status.IDENTIFIED else MANUAL_REASON,
                    only_if_new=outcome == status.IDENTIFIED,
                    snapshot=snapshot,
                    earlier=entry.write_ref.get("pending"),
                    sending=partial(self._sending, entry),
                ),
            )
        self._place(entry)
        self._redraw(entry)

    @staticmethod
    def _subject_of(entry: _Entry) -> Any:
        """The observation as it was read, whichever site the entry is on."""
        prepared = (entry.parent or entry).prepared
        if prepared is None:
            return None
        if entry.parent is None:
            return prepared.subject
        return prepared.linked.subject if prepared.linked else None

    def _post_inat(self, entry: _Entry, target: Target, plain: bool) -> None:
        guard, disagreement = None, None
        if not plain:
            # A name typed in by hand doesn't know what it would disagree with.
            subject = self._subject_of(entry)
            disagreement = target.disagreement or (
                True
                if subject is not None
                and target.taxon_id != subject.current_taxon_id
                and target.taxon_id in subject.current_ancestry
                else None
            )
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
                disagreement=disagreement,
                guard=guard,
            )
        except ValueError as exc:
            self._post_failed(entry, str(exc))
            return
        entry.action_id = result.action_id
        entry.write_ref = {"action_id": entry.action_id}
        if entry.previous:  # the next session may have to go back to it
            entry.write_ref["previous"] = entry.previous
        self._save(entry, status=entry.status, name=entry.name, taxon_id=entry.taxon_id,
                   write_ref=entry.write_ref, posted_at=None)
        self._dispatch(entry, entry.action_id)

    def _dispatch(self, entry: _Entry, action_id: int) -> None:
        # The journal hands back an unfinished action rather than queue it twice. One
        # that is known not to have been applied can simply be sent again.
        self.manager.retry_definite_failure(action_id)
        _sent, rejected = self.manager.request_dispatch_actions_with_results((action_id,))
        if not rejected:
            return
        state = str((self._journal(entry.obs_id, action_id) or {}).get("state") or "")
        if state in {"queued", "failed_retryable"}:
            self._problem(
                entry, rejected[0].reason, partial(self._dispatch, entry, action_id)
            )
        elif state in {"submitted_unverified", "ambiguous"}:
            self._check_later(entry, action_id, state)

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
        (entry.write_ref or {}).pop("previous", None)
        self._save(entry, status=entry.status, posted_at=when, write_ref=entry.write_ref or {})
        then, entry.then = entry.then, None
        if then is not None:
            self._replace(entry, then[0])
            return
        self._place(entry)
        self._redraw(entry)

    def _post_failed(self, entry: _Entry, why: str) -> None:
        """An error, unlike a post that was skipped for a good reason."""
        post, counted = entry.retry_post, entry.parent is None and entry.automatic

        def again() -> None:
            if counted:
                entry.automatic = True
                self.auto_done += 1
            post()

        self._not_posted(entry, why)
        self._problem(entry, why, again)

    def _not_posted(self, entry: _Entry, why: str, *, outcome: str = status.NEEDS_REVIEW) -> None:
        """Nothing reached the site, so the observation goes back to the user."""
        if entry.parent is None and entry.automatic and entry.status == status.IDENTIFIED:
            self.auto_done = max(0, self.auto_done - 1)
        entry.automatic = False
        entry.busy, entry.note, entry.then, entry.goal = "", why, None, ""
        if entry.previous:
            entry.note = f"still {entry.previous['name']}: {why}"
        else:
            entry.previous = {"status": outcome, "write_ref": self._pending(entry), "posted_at": None}
        self._restore_previous(entry)
        self._place(entry)
        self._redraw(entry)
        self.statusBar().showMessage(f"{entry.where} wasn’t identified: {why}", 20000)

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
                self._posted(entry, _sent_at(action))
        elif state in {"submitted_unverified", "ambiguous"}:
            self._check_later(entry, entry.action_id, state)
        elif state == "cancelled" and entry.busy:
            reason = guard_skip_reason(action.get("last_error_json"))
            if reason == SKIP_ALREADY_IDENTIFIED_TARGET:
                self._not_posted(entry, SKIP_REASON_TEXT[reason], outcome=status.ALREADY)
            else:
                self._not_posted(entry, SKIP_REASON_TEXT.get(reason, "it was cancelled"))
        elif state in {"failed_retryable", "failed_terminal"} and entry.busy:
            self._cancel_unposted(entry)
            self._post_failed(entry, _why_refused(action))
        elif state in {"cancelled", "failed_terminal"} and entry.is_posted and entry.posted_at is None:
            # Sent by an earlier session, whose window is gone.
            self._not_posted(entry, "it wasn’t posted")
        elif state == "tracking_cancelled" and entry.busy:
            self._stop_tracking(entry, "never confirmed, and no longer being checked")

    def _cancel_unposted(self, entry: _Entry) -> bool:
        """Drop an ID that is known not to have been sent, without hearing back about it."""
        action_id, entry.action_id = entry.action_id, 0
        if action_id and self.manager.cancel_unposted(action_id):
            return True
        entry.action_id = action_id
        return False

    def _stop_tracking(self, entry: _Entry, note: str) -> None:
        """The user gave up on it under Pending actions. It may have gone through."""
        then, entry.then = entry.then, None
        entry.busy, entry.note = "", note
        if then is None:
            entry.goal = ""
        self._place(entry)
        self._redraw(entry)
        if then is not None:
            self._replace(entry, then[0])

    def _check_later(self, entry: _Entry, action_id: int, state: str) -> None:
        """Read the observation again to learn whether a write landed. Never resends."""
        if entry.checks >= _MAX_VERIFICATIONS:
            then = entry.then
            entry.busy, entry.then, entry.goal = "", None, ""
            entry.note = "couldn’t be confirmed; see Pending actions"
            self._place(entry)
            undoing = action_id == entry.undo_id

            def again() -> None:
                # Every way of sending it again reads the observation first.
                if undoing:
                    entry.undo_id = 0
                self.manager.cancel(action_id)
                if undoing:
                    self._replace(entry, then[0] if then else None)
                elif entry.retry_post is not None:
                    entry.retry_post()

            self._problem(entry, "It couldn’t be confirmed that this went through.", again)
            return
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

        before = entry.write_ref or {}

        def work() -> tuple[dict[str, Any], float, str]:
            unsent.discard(entry)
            try:
                ref = dict(write())
                left = str(ref.pop("left", ""))
                # A name found to have gone through earlier keeps its own time.
                when = float(ref.get("at") or time.time())
            except MOWriteUncertain:
                raise  # what was saved before sending stands
            except ReconciliationCancelled:
                entry.write_ref = before  # it was never sent
                self._save(entry, status=status.NEEDS_REVIEW, write_ref=before)
                raise
            except Exception:
                entry.write_ref = before  # plainly refused
                self._save(entry, write_ref=before)
                raise
            # Saved here so that closing the window can't lose track of the ID.
            self._save(entry, write_ref=ref, posted_at=when)
            return ref, when, left

        def done(result: tuple[dict[str, Any], float, str]) -> None:
            entry.write_ref, when, left = result
            entry.note = left or entry.note
            self._posted(entry, when)

        self._run(self.writes, work, done, partial(self._mo_failed, entry))

    def _sending(self, entry: _Entry, pending: dict[str, Any]) -> None:
        """Called by the worker right before a name goes out."""
        entry.write_ref = {"pending": pending}
        self._save(entry, write_ref=entry.write_ref)

    def _mo_failed(self, entry: _Entry, exc: Exception) -> None:
        if isinstance(exc, MOWriteUncertain):
            retry = entry.retry_post
            entry.busy, entry.then, entry.note = "", None, str(exc)
            self._place(entry)
            self._problem(entry, str(exc), retry)
        elif isinstance(exc, ReconciliationCancelled):
            self._not_posted(entry, "the window closed")
        elif isinstance(exc, MOAlreadyNamed):
            self._not_posted(entry, str(exc))
        else:
            self._post_failed(entry, str(exc))

    # -- corrections ---------------------------------------------------------------

    def _replace(self, entry: _Entry, target: Target | None) -> None:
        """Take back an ID that was posted, then post another name if there is one."""
        if entry.busy:
            entry.then = (target,)
            entry.note = "will change as soon as the first ID is confirmed"
            if entry.undo_id:
                self._save_undo(entry)
            self._place(entry)
            self._redraw(entry)
            return
        there = entry.is_posted and not self._in_doubt(entry)
        if target is not None and target.taxon_id == entry.taxon_id and there:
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
            dropped = self._cancel_unposted(entry)
            if target is None:
                if dropped:
                    self._not_posted(entry, "it was cancelled before it was sent")
                    return
                self._tell("This ID can’t be deleted from here because it was never confirmed. "
                           "Open the observation to delete it there.")
                return
            if dropped and entry.previous:
                self._restore_previous(entry)
                if target.taxon_id == entry.taxon_id:
                    entry.note = ""
                    self._place(entry)
                    self._redraw(entry)
                    return
                self._post(entry, target, status.CORRECTED, plain=True, replaces_old=True)
                return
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
        entry.action_id = action_id
        self._save_undo(entry)
        entry.busy = "deleting the old ID…" if recent else "withdrawing the old ID…"
        self._place(entry)
        self._redraw(entry)
        self._dispatch(entry, entry.undo_id)

    def _save_undo(self, entry: _Entry) -> None:
        """Enough for the next session to finish the correction's bookkeeping."""
        entry.write_ref = {
            "action_id": entry.action_id,
            "undo_id": entry.undo_id,
            "replacing": bool(entry.then and entry.then[0] is not None),
        }
        self._save(entry, write_ref=entry.write_ref)

    def _undo_changed(self, entry: _Entry, action: dict[str, Any]) -> None:
        state = str(action.get("state") or "")
        if state == "confirmed":
            self._undone(entry, "")
        elif state in {"submitted_unverified", "ambiguous"}:
            self._check_later(entry, entry.undo_id, state)
        elif not entry.busy and state in {"failed_terminal", "cancelled", "tracking_cancelled"}:
            # Left over from an earlier session, or no longer waited for.
            entry.undo_id, entry.write_ref = 0, {"action_id": entry.action_id}
            entry.note = "the ID wasn’t deleted; check it on iNaturalist"
            self._save(entry, write_ref=entry.write_ref)
            self._place(entry)
            self._redraw(entry)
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
            self._problem(
                entry,
                f"The ID couldn’t be deleted: {_why_refused(action)}",
                partial(self._replace, entry, None),
            )
        elif state == "tracking_cancelled" and entry.busy:
            entry.undo_id, entry.write_ref = 0, {"action_id": entry.action_id}
            self._save(entry, write_ref=entry.write_ref)
            target = entry.then[0] if entry.then else None
            if target is not None:
                self._undone(entry, "the old ID may still show as withdrawn", target)
                return
            entry.then = None
            self._stop_tracking(entry, "the deletion was never confirmed; check it on iNaturalist")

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
        self._gone(entry, note)
        self._place(entry)
        self._redraw(entry)

    def _replace_mo(self, entry: _Entry, target: Target | None) -> None:
        ref = dict(entry.write_ref or {})
        if not ref.get("naming_id"):
            if target is not None:
                # Posting reads the observation first, and settles the earlier attempt.
                self._post(entry, target, status.CORRECTED)
                return
            self._tell("This ID was never confirmed. Open the observation to check it there first.")
            return
        recent = time.time() - float(entry.posted_at or 0) < DELETE_WITHIN_SECONDS
        # Marked before anything is sent, so that a session that starts meanwhile, or
        # after a crash, doesn't take the old name for granted.
        ref.pop("removing", None)
        entry.write_ref = {**ref, "removing": True}
        self._save(entry, write_ref=entry.write_ref)
        # The user can change their mind until the old name is gone.
        entry.busy, entry.then = "removing the old name…", (target,)
        self._place(entry)
        self._redraw(entry)

        def work() -> str:
            # Any failure leaves the mark, as an earlier step may have gone through. It
            # can be taken back again, whether or not it is still there.
            left = self.namer.remove(entry.obs_id, ref, recent=recent, cancelled=self.cancelled.is_set)
            # Saved here so that closing the window can't leave the old name on record.
            replacing = bool(entry.then and entry.then[0] is not None)
            self._save(
                entry,
                status=status.NEEDS_REVIEW if replacing else status.REMOVED,
                write_ref={},
                posted_at=None,
            )
            return left

        self._run(
            self.writes, work, partial(self._undone, entry), partial(self._mo_undo_failed, entry)
        )

    def _mo_undo_failed(self, entry: _Entry, exc: Exception) -> None:
        target = entry.then[0] if entry.then else None
        entry.busy, entry.then, entry.note, entry.goal = "", None, str(exc), ""
        self._place(entry)
        self._redraw(entry)
        if not isinstance(exc, ReconciliationCancelled):
            self._problem(entry, str(exc), partial(self._replace, entry, target))

    # -- the linked record on the other site --------------------------------------------

    def _identify_linked(self) -> None:
        """The user wants it there whatever Vision made of its photos."""
        entry = self.current
        if entry is not None and self._can_link(entry):
            self._sync_linked(entry, entry.name, asked=True)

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

    def _sync_linked(self, entry: _Entry, name: str, *, asked: bool = False) -> None:
        """Give the linked record the name this one is getting, at the same time, or
        with no name take our ID back there."""
        if entry.parent is not None or not entry.linked_id:
            return
        if self.engine is None or self.engine.other is None:
            return
        mirror = entry.mirror
        live = mirror is not None and mirror.is_posted
        if not name:
            if mirror is not None:
                mirror.goal, mirror.ticket, mirror.looking_up = "", mirror.ticket + 1, False
                if not live and mirror.busy:  # looking up a name that isn't wanted now
                    mirror.busy, mirror.note = "", ""
                    self._place(entry)
            if live:
                self._replace(mirror, None)
            return
        if live and not self._in_doubt(mirror):
            coming = mirror.goal or mirror.name
            if mirror.busy and mirror.then is not None and not mirror.looking_up:
                # On its way out, or changing. A lookup's name is newer than that.
                coming = mirror.then[0].name if mirror.then[0] else ""
            if coming and same_name(coming, name):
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
        mirror.goal, mirror.ticket = name, mirror.ticket + 1
        ticket = mirror.ticket
        automatic = entry.status == status.IDENTIFIED and not asked

        def found(result: tuple[Any, Target | None, str]) -> None:
            if ticket != mirror.ticket:
                return
            subject, target, problem = result
            mirror.looking_up = False
            mirror.uuid, mirror.automatic = subject.uuid, automatic
            if live:
                self._replace(mirror, target)
                self._place(entry)
                if target is None:
                    self._tell(f"{problem}, so your ID on {mirror.where} is being removed.")
                return
            mirror.busy = ""
            mine = [r.label for r in subject.my_identifications]
            # An unconfirmed one of ours goes on to be settled, so that it can be undone.
            if subject.already_mine(name, lambda: target) and not self._pending(mirror):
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

        linked = entry.prepared.linked if entry.prepared else None
        if (
            linked is not None
            and not mirror.written
            and (linked.target or linked.problem)
            and same_name(name, entry.prepared.assessment.dna_name)
        ):
            # Looked up while it was being prepared.
            found((linked.subject, linked.target, linked.problem))
            return
        mirror.looking_up = True  # the run waits for this too
        if not live:
            mirror.busy, mirror.note = "looking up the name…", ""
        self._place(entry)
        self._redraw(entry)
        site, linked_id = self.engine.other, entry.linked_id

        def find() -> tuple[Any, Target | None, str]:
            subject = site.load_linked([linked_id], self.cancelled.is_set).get(linked_id)
            if subject is None:
                raise LookupError("the linked record couldn’t be loaded")
            return (subject, *site.resolve(name, subject, self.cancelled.is_set))

        def lost(exc: Exception) -> None:
            if ticket != mirror.ticket:
                return
            if not live:
                mirror.busy = ""
            mirror.goal, mirror.looking_up = "", False
            mirror.note = f"not {'changed' if live else 'identified'}: {exc}"
            self._place(entry)
            self._problem(mirror, str(exc), partial(self._sync_linked, entry, name, asked=asked))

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
        self.looking = None
        self._drop_problem(entry)
        if entry.is_posted:
            self._replace(entry, target)
        elif not entry.busy:
            entry.automatic = False
            self._post(entry, target, status.APPROVED)
        self._sync_linked(entry, target.name)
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
        looking = self.looking = object()

        def found(result: tuple[Target | None, str]) -> None:
            if self.looking is not looking:
                return  # the user did something else meanwhile
            self.looking = None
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

    def _forget_lookup(self) -> None:
        if self.looking is not None and self.current is not None:
            self.looking = None
            self._tell(f"The name for #{self.current.obs_id} wasn’t used, because you moved on.")

    def _skip(self) -> None:
        entry = self.current
        if self._just_moved_on() or entry is None or not self.skip_button.isEnabled():
            return
        self.looking = None
        self._drop_problem(entry)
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
            self.looking = None
            self._drop_problem(entry)
            self._replace(entry, None)
            self._sync_linked(entry, "")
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
        self._load(entry)

    def _load(self, entry: _Entry) -> None:
        """Read an entry of an earlier session, and show it if the user is waiting."""
        if entry.loading:
            return
        entry.loading = True

        def opened(prepared: Prepared) -> None:
            entry.loading = False
            for photo in self._all_photos(prepared):
                self._warm_photo(photo)
            newer = entry.prepared is not None  # a run got to it meanwhile
            if not newer:
                self._attach(entry, prepared)
            if entry.status == status.NEEDS_REVIEW and not newer:
                entry.score = prepared.assessment.score
                entry.name = prepared.assessment.dna_name or entry.name
                self._save(entry, score=entry.score, evidence=prepared.evidence())
                self._place(entry)
            if self.opening == entry.obs_id:
                self.statusBar().clearMessage()
                self._show(entry)

        def missing(exc: Exception) -> None:
            entry.loading = False
            entry.note = str(exc)
            self._place(entry)
            if self.opening == entry.obs_id:
                # Show what is left of it, so it can still be skipped.
                if self.current is not entry:
                    self._forget_lookup()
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
        text = f"{score}  {entry.name or 'No name'}\n#{entry.obs_id}"
        if entry.busy or entry.status != status.NEEDS_REVIEW:  # the list's title says that one
            text += f" · {state}"
        if entry.note:
            text += f"\n{entry.note}"
        if linked := self._linked_text(entry):
            text += f"\n{linked}"
        item.setText(text)
        item.setForeground(QColor(self._color(entry)))
        item.setToolTip(text)
        self._refresh_titles()
        if entry is self.posting:
            # Later, as the caller may have more to do on this entry.
            QTimer.singleShot(0, self._posting_settled)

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
        if self.look_ahead:
            extras.append(f"{len(self.ready)} ready")
        self.counter.setText("  ·  ".join([t for t in (text, *extras) if t]))

    def _progress(self, text: str) -> None:
        # Only worth showing when the user has nothing else to look at.
        if not self.closed and self.automatic and not self.paused and self.posting is None:
            self.activity.setText(text)

    def _passed_over(self, obs_id: int, outcome: str, why: str) -> None:
        if self.closed:
            return
        if outcome == "failed":
            self.failed += 1  # not on the reviewed list, so a later run tries again
        else:
            self.passed += 1
        self.again.discard(obs_id)
        entry = self.entries.get(obs_id)
        if entry is not None and self._untouched(entry) and outcome != "failed":
            if outcome == status.ALREADY:
                entry.status = outcome
                self._save(entry, status=outcome)
            else:
                entry.note = why
            self._place(entry)
            self._redraw(entry)
        self.statusBar().showMessage(f"#{obs_id} passed over: {why}", 15000)
        self._refresh_titles()

    def _usage(self, text: str) -> None:
        if text and not self.closed:
            self.usage_label.setText(text)

    # -- the observation ---------------------------------------------------------------------

    def _show(self, entry: _Entry, *, unasked: bool = False) -> None:
        if entry.prepared is None:
            item = self.items.get(entry.obs_id)
            if item is not None:
                self._item_clicked(item)
            return
        changed = self.current is not entry
        if changed:
            self._forget_lookup()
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
        self.shown_at = time.monotonic() if unasked else 0.0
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
        assessment = entry.prepared.assessment
        score = entry.score if entry.score is not None else assessment.score
        # Once posted, our own ID is one of the reasons to review it.
        good = assessment.automatic or (entry.is_posted and assessment.agrees)
        color = GREEN if good else AMBER if score >= 50 else RED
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
        failed = self._failed(entry)
        self.alert_text.setText("\n".join(f"{e.where}: {e.error}" for e in failed))
        self.alert_box.setVisible(bool(failed))
        self.info.setHtml(self._info_html(entry))
        self._refresh_names(entry)
        self._refresh_buttons()

    def _refresh_names(self, entry: _Entry) -> None:
        while self.names_row.count():
            widget = self.names_row.takeAt(0).widget()
            if widget is not None:
                widget.hide()  # out of the layout it would float until it is deleted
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
        if assessment.automatic and self._untouched(entry):
            parts.append(
                f"<h3 style='color:{GREEN}'>Good enough to post automatically</h3>"
                "<p>The next run does that, or press Enter now.</p>"
            )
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
                f"<p>{label}<b style='color:{GREEN}'>{esc(str(best['name']))}</b><br>"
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
        return self._all_photos(prepared) if prepared else ()

    @staticmethod
    def _all_photos(prepared: Prepared) -> tuple[Photo, ...]:
        linked = prepared.linked.subject.photos if prepared.linked else ()
        return prepared.subject.photos + linked

    def _warm_photo(self, photo: Photo) -> None:
        """Fetch to disk only, after anything that is wanted on screen."""

        def work() -> None:
            for kind in ("thumb", "full"):
                if self.cancelled.is_set():
                    return
                try:
                    self._photo_bytes(photo, kind)
                except Exception as exc:
                    log.debug("Photo %s failed: %s", photo.photo_id, type(exc).__name__)

        self.photos.start(work, -1)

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

    def _chime(self, *, alarm: bool = False) -> None:
        try:
            from PySide6.QtMultimedia import QSoundEffect

            path = Path(self.settings.cache_dir) / f"dna_vision_{'alarm' if alarm else 'done'}.wav"
            if not path.exists():
                write_chime(path, ALARM_NOTES if alarm else DONE_NOTES)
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
            self._save(entry, status=status.NEEDS_REVIEW, write_ref=self._pending(entry))
        super().closeEvent(event)


def _sent_at(action: dict[str, Any]) -> float:
    """When the ID was posted. It can be confirmed much later, and its age decides
    whether it may still be deleted."""
    return float(
        action.get("attempt_started_at")
        or action.get("confirmed_at")
        or action.get("updated_at")
        or time.time()
    )


def _why_refused(action: dict[str, Any]) -> str:
    """The journal keeps a status code, never the server's own words."""
    try:
        details = json.loads(action.get("last_error_json") or "{}")
    except ValueError:
        details = {}
    code = details.get("status") if isinstance(details, dict) else None
    if code in {401, 403}:
        return "iNaturalist didn’t accept your sign-in. Sign in again, then try again."
    if code:
        return f"iNaturalist refused it (HTTP {code})."
    return "iNaturalist couldn’t be reached."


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


DONE_NOTES = ((659.25, 0.16), (987.77, 0.42))
ALARM_NOTES = ((440.0, 0.18), (330.0, 0.18), (440.0, 0.18), (330.0, 0.4))


def write_chime(path: Path, notes: tuple[tuple[float, float], ...] = DONE_NOTES) -> None:
    """Notes of (hertz, seconds), each fading out."""
    rate = 44100
    frames = bytearray()
    for note, seconds in notes:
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
