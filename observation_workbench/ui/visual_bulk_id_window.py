"""Visual Bulk Identify: a dense thumbnail grid for one-click identifications.

Left-click queues the session's identification for exactly that observation,
right-click opens the full observation viewer, middle-click opens it on
iNaturalist.  Every write goes through the application's
``IdentifyActionManager`` (durable journal, account preflight, verification)
with a journaled write-time guard; this window only decides *which* journal
rows it authorizes, and derives every thumbnail status from the journal.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QObject,
    QPoint,
    QRect,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QKeySequence,
    QPainter,
    QPen,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QLabel,
    QListView,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSlider,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.api.client import INatClient
from observation_workbench.models import StudyObservation
from observation_workbench.services.identify_actions import IdentifyActionManager
from observation_workbench.services.image_cache import ImageCache
from observation_workbench.services.visual_bulk_id import (
    COMPLETED_STATUSES,
    DEFAULT_THUMBNAIL_SIZE,
    LOCAL_SKIP_PREFIX,
    MAX_THUMBNAIL_SIZE,
    MIN_THUMBNAIL_SIZE,
    MODE_SELECT,
    PENDING_STATUSES,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PENDING,
    STATUS_POSTED,
    STATUS_SELECTED,
    STATUS_SKIPPED,
    STATUS_SUBMITTING,
    STATUS_UNCERTAIN,
    STATUS_WITHDRAWING,
    STATUS_WITHDRAWN,
    ItemStatus,
    StablePage,
    VisualBulkConfig,
    fetch_observations_by_ids,
    action_matches_config,
    fetch_stable_page,
    item_status,
    local_click_check,
    observation_has_dna_barcode,
    session_key,
    tooltip_html,
)
from observation_workbench.services.identification_guard import (
    SKIP_DNA_BARCODE,
    SKIP_RELATIONSHIP_CHANGED,
    SKIP_SOURCE_CHANGED,
    guard_skip_reason,
    user_current_identifications,
)
from observation_workbench.storage.cache_db import CacheDB
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui.external_links import open_external_url_silently
from observation_workbench.ui.visual_bulk_thumbnails import (
    ThumbnailLoader,
    bucket_for_pixels,
    retire_pool,
)

log = logging.getLogger(__name__)

_GAP = 2  # pixels between tiles
_PREFETCH_SCREENS = 1.5
_RESTORE_CHUNK = 400
# Write-time guard skips that mean the grid's copy of the observation is stale.
_REFRESH_ON_SKIP_REASONS = frozenset(
    {SKIP_RELATIONSHIP_CHANGED, SKIP_SOURCE_CHANGED, SKIP_DNA_BARCODE}
)

STATUS_COLORS = {
    STATUS_SELECTED: QColor("#00e5ff"),
    STATUS_PENDING: QColor("#ffb300"),
    STATUS_PAUSED: QColor("#ff7043"),
    STATUS_SUBMITTING: QColor("#29b6f6"),
    STATUS_POSTED: QColor("#43a047"),
    STATUS_SKIPPED: QColor("#8d8d8d"),
    STATUS_FAILED: QColor("#e53935"),
    STATUS_UNCERTAIN: QColor("#ab47bc"),
    STATUS_WITHDRAWING: QColor("#ffb300"),
    STATUS_WITHDRAWN: QColor("#78909c"),
}
STATUS_GLYPHS = {
    STATUS_SELECTED: "●",
    STATUS_PENDING: "…",
    STATUS_PAUSED: "Ⅱ",
    STATUS_SUBMITTING: "↑",
    STATUS_POSTED: "✓",
    STATUS_SKIPPED: "⦸",
    STATUS_FAILED: "✗",
    STATUS_UNCERTAIN: "?",
    STATUS_WITHDRAWING: "↶",
    STATUS_WITHDRAWN: "↶",
}


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass
class _Row:
    obs_id: int
    observation: Optional[StudyObservation] = None
    action_id: Optional[int] = None
    withdraw_action_id: Optional[int] = None
    local_state: str = ""
    selected: bool = False
    unavailable: bool = False
    # The user answered Yes to the DNA Barcode ITS warning for this tile.
    dna_confirmed: bool = False
    status: ItemStatus = ItemStatus()

    @property
    def display_status(self) -> str:
        # Selection always wins: only tiles without a pending, posted or
        # uncertain write can be selected, and every selected tile is
        # submitted, so it must look selected whatever its last outcome was.
        if self.selected:
            return STATUS_SELECTED
        return self.status.status


class _GridModel(QAbstractListModel):
    """Rows in fixed grid order; positions never change once appended."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.rows: list[_Row] = []
        self.by_obs: dict[int, int] = {}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self.rows):
            return None
        row = self.rows[index.row()]
        if role == Qt.ItemDataRole.ToolTipRole:
            if row.observation is None:
                return (
                    f"#{row.obs_id} is no longer available"
                    if row.unavailable
                    else f"Loading #{row.obs_id}…"
                )
            return tooltip_html(row.observation, row.status)
        if role == Qt.ItemDataRole.UserRole:
            return row
        return None

    def append(self, rows: list[_Row]) -> None:
        if not rows:
            return
        start = len(self.rows)
        self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
        for offset, row in enumerate(rows):
            self.by_obs[row.obs_id] = start + offset
            self.rows.append(row)
        self.endInsertRows()

    def row_for(self, obs_id: int) -> Optional[_Row]:
        position = self.by_obs.get(int(obs_id))
        return self.rows[position] if position is not None else None

    def touch(self, obs_id: int) -> None:
        position = self.by_obs.get(int(obs_id))
        if position is not None:
            index = self.index(position)
            self.dataChanged.emit(index, index)

    def touch_all(self) -> None:
        if self.rows:
            self.dataChanged.emit(self.index(0), self.index(len(self.rows) - 1))


# ---------------------------------------------------------------------------
# Painting
# ---------------------------------------------------------------------------


class _TileDelegate(QStyledItemDelegate):
    def __init__(self, window: "VisualBulkIdWindow") -> None:
        super().__init__(window)
        self._window = window
        self._badge_font = QFont()
        self._badge_font.setBold(True)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        size = self._window.cell_size
        return QSize(size, size)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        row: _Row = index.data(Qt.ItemDataRole.UserRole)
        if row is None:
            return
        rect = option.rect.adjusted(0, 0, -_GAP, -_GAP)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(rect, QColor("#151515"))
        if self._window.is_hidden(row.obs_id):
            painter.restore()
            return
        pixmap = self._window.thumbnail_for(row)
        if pixmap is not None and not pixmap.isNull():
            scaled = pixmap.size().scaled(
                rect.size(), Qt.AspectRatioMode.KeepAspectRatio
            )
            target = QRect(QPoint(0, 0), scaled)
            target.moveCenter(rect.center())
            painter.drawPixmap(target, pixmap)
        else:
            painter.setPen(QColor("#6f6f6f"))
            text = self._window.placeholder_text(row)
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

        status = row.display_status
        if status in COMPLETED_STATUSES:
            painter.fillRect(rect, QColor(0, 0, 0, 90))
        color = STATUS_COLORS.get(status)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        if color is not None:
            pen = QPen(color, 4)
            if status == STATUS_PAUSED:
                pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect.adjusted(2, 2, -2, -2))
        elif hovered:
            painter.setPen(QPen(QColor(255, 255, 255, 160), 1))
            painter.drawRect(rect.adjusted(0, 0, -1, -1))

        badge = max(14, min(26, rect.width() // 8))
        if color is not None:
            circle = QRect(rect.right() - badge - 4, rect.top() + 4, badge, badge)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(color))
            painter.drawEllipse(circle)
            font = QFont(self._badge_font)
            font.setPixelSize(max(9, int(badge * 0.62)))
            painter.setFont(font)
            painter.setPen(QColor("#000000"))
            painter.drawText(
                circle, Qt.AlignmentFlag.AlignCenter, STATUS_GLYPHS[status]
            )

        obs = row.observation
        small = QFont(self._badge_font)
        small.setPixelSize(max(9, badge // 2 + 1))
        painter.setFont(small)
        if obs is not None and (obs.dna_barcode_its or "").strip():
            self._label(painter, rect, "DNA", QColor("#ffd54f"), left=True)
        if obs is not None and len(obs.photos) > 1:
            self._label(
                painter, rect, str(len(obs.photos)), QColor("#e0e0e0"), left=False
            )
        painter.restore()

    @staticmethod
    def _label(
        painter: QPainter, rect: QRect, text: str, color: QColor, *, left: bool
    ) -> None:
        metrics = painter.fontMetrics()
        width = metrics.horizontalAdvance(text) + 6
        height = metrics.height() + 2
        x = rect.left() + 4 if left else rect.right() - width - 4
        box = QRect(x, rect.bottom() - height - 4, width, height)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 170))
        painter.drawRoundedRect(box, 3, 3)
        painter.setPen(color)
        painter.drawText(box, Qt.AlignmentFlag.AlignCenter, text)


class _GridView(QListView):
    tile_clicked = Signal(int, object)  # row index, keyboard modifiers
    tile_inspect = Signal(int)
    tile_open = Signal(int)
    tile_hovered = Signal(int)
    viewport_resized = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._press_row = -1
        self._hover_row = -1
        # Always reserve the scrollbar so stretching cells to the viewport
        # width cannot oscillate as the scrollbar appears and disappears.
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setViewMode(QListView.ViewMode.IconMode)
        self.setFlow(QListView.Flow.LeftToRight)
        self.setWrapping(True)
        self.setMovement(QListView.Movement.Static)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setUniformItemSizes(True)
        self.setSpacing(0)
        self.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setMouseTracking(True)
        self.setFrameShape(QListView.Shape.NoFrame)
        self.setStyleSheet("QListView { background: #0c0c0c; }")
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        self._press_row = index.row() if index.isValid() else -1
        self.setFocus()
        event.accept()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        # A double click is two explicit clicks; never treat it as an extra one.
        event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        row = index.row() if index.isValid() else -1
        pressed, self._press_row = self._press_row, -1
        if row < 0 or row != pressed:
            event.accept()
            return
        button = event.button()
        if button == Qt.MouseButton.LeftButton:
            self.tile_clicked.emit(row, event.modifiers())
        elif button == Qt.MouseButton.RightButton:
            self.tile_inspect.emit(row)
        elif button == Qt.MouseButton.MiddleButton:
            self.tile_open.emit(row)
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        index = self.indexAt(event.position().toPoint())
        row = index.row() if index.isValid() else -1
        if row != self._hover_row:
            # Repaint only the two tiles whose hover outline changed.
            for previous in (self._hover_row, row):
                if previous >= 0 and self.model() is not None:
                    self.update(self.model().index(previous, 0))
            self._hover_row = row
            self.tile_hovered.emit(row)
        event.accept()

    def leaveEvent(self, event) -> None:  # noqa: N802
        if self._hover_row >= 0 and self.model() is not None:
            self.update(self.model().index(self._hover_row, 0))
        self._hover_row = -1
        self.tile_hovered.emit(-1)
        super().leaveEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.viewport_resized.emit()

    def visible_range(self, extra_screens: float = 0.0) -> tuple[int, int]:
        count = self.model().rowCount() if self.model() is not None else 0
        if count == 0:
            return 0, -1
        rect = self.viewport().rect()
        grid = self.gridSize()
        cols = max(1, rect.width() // max(1, grid.width()))
        first_index = self.indexAt(QPoint(_GAP + 1, _GAP + 1))
        if first_index.isValid():
            first = first_index.row()
        else:
            first = (self.verticalScrollBar().value() // max(1, grid.height())) * cols
        first -= first % cols
        lines = rect.height() // max(1, grid.height()) + 2
        last = first + cols * lines - 1
        extra = int(cols * lines * extra_screens)
        return max(0, min(first, count - 1)), min(count - 1, last + extra)


# ---------------------------------------------------------------------------
# Background page loading
# ---------------------------------------------------------------------------


class _PageSignals(QObject):
    finished = Signal(int, str, object)  # generation, kind, payload
    failed = Signal(int, str, str)


class _PageWorker(QRunnable):
    def __init__(self, generation: int, kind: str, job: Callable[[], Any]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self.generation = generation
        self.kind = kind
        self.job = job
        self.signals = _PageSignals()

    def run(self) -> None:
        try:
            result = self.job()
        except Exception as exc:
            self.signals.failed.emit(self.generation, self.kind, _safe_error(exc))
            return
        self.signals.finished.emit(self.generation, self.kind, result)


def _safe_error(exc: BaseException) -> str:
    status = getattr(exc, "status_code", None)
    name = type(exc).__name__
    return f"{name} (HTTP {status})" if status else name


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------


class VisualBulkIdWindow(QMainWindow):
    """One review session: a URL, a target taxon, and an account."""

    sign_in_requested = Signal()
    pending_actions_requested = Signal()

    def __init__(
        self,
        config: VisualBulkConfig,
        *,
        login: str,
        settings: AppSettings,
        client: INatClient,
        db: CacheDB,
        cache: ImageCache,
        action_manager: IdentifyActionManager,
        read_token_provider: Callable[[], str],
        open_viewer: Callable[[StudyObservation], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._config = config
        self._login = login
        self._settings = settings
        self._client = client
        self._db = db
        self._manager = action_manager
        self._read_token = read_token_provider
        self._open_viewer = open_viewer
        self._closed = False
        self._generation = 0
        # Unparented: on close the pool is retired, not destroyed, so a running
        # network read can never block the GUI in QThreadPool's destructor.
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(1)
        self._live_signals: set[_PageSignals] = set()
        self._loading = False
        self._restoring = False
        self._load_error = ""
        self._session_key = session_key(
            login, config.source_key, config.target_taxon_id
        )
        previous = db.get_visual_bulk_session(self._session_key)
        previous_config = (
            VisualBulkConfig.from_json(str(previous.get("config_json") or ""))
            if previous
            else None
        )
        if (
            previous_config is not None
            and previous_config.exclude_identified != config.exclude_identified
        ):
            # The saved cursor was advanced under the other exclusion policy
            # (excluded IDs are never stored), so page again from the start.
            # Already-known tiles keep their positions; append dedupes them.
            db.update_visual_bulk_session(self._session_key, cursor=0, exhausted=0)
        self._session = db.upsert_visual_bulk_session(
            self._session_key,
            account_login=login,
            source_key=config.source_key,
            display_url=config.display_url,
            target_taxon_id=config.target_taxon_id,
            config_json=config.as_json(),
        )
        self._cursor = int(self._session.get("cursor") or 0)
        # Re-check for observations added since the last visit: the id_above
        # cursor makes one more fetch past the saved end safe and cheap.
        self._exhausted = False
        self._total_results = int(self._session.get("total_results") or 0)
        self._excluded = int(self._session.get("excluded_count") or 0)
        self._restore_queue: list[int] = []
        self._refreshing: set[int] = set()
        self._restore_scroll_obs_id = int(self._session.get("scroll_obs_id") or 0)
        self._action_rows: dict[int, dict[str, Any]] = {}
        self._action_to_obs: dict[int, int] = {}
        self._undo_stack: list[int] = []
        self._hidden: set[int] = set()
        # Restored tiles the session's exclusion option now hides (rows that
        # carry a journal action from this grid always stay visible).
        self._excluded_obs: set[int] = set()
        # Tiles whose post-skip/withdrawal re-read failed: their snapshot is
        # stale, so a click retries the read instead of identifying.
        self._refresh_failed: set[int] = set()
        self._paused = False
        self._verify_queue: list[int] = []
        self._hover_row = -1
        state = settings.visual_bulk_state
        self.thumbnail_size = _clamp_size(state.get("thumbnail_size"))

        self.setWindowTitle(
            f"Visual Bulk Identify → {config.target_taxon_name} — {config.display_url}"
        )
        self._thumbs = ThumbnailLoader(client, cache, parent=self)
        self._thumbs.ready.connect(self._on_thumbnail_ready)
        self._model = _GridModel(self)
        self._view = _GridView(self)
        self._view.setModel(self._model)
        self._delegate = _TileDelegate(self)
        self._view.setItemDelegate(self._delegate)
        self._apply_grid_size()
        self._view.tile_clicked.connect(self._on_tile_clicked)
        self._view.tile_inspect.connect(self._on_tile_inspect)
        self._view.tile_open.connect(self._on_tile_open)
        self._view.tile_hovered.connect(self._on_tile_hovered)
        self._view.verticalScrollBar().valueChanged.connect(self._schedule_visible_work)
        self._view.viewport_resized.connect(self._on_viewport_resized)

        self._build_toolbar(state)
        central = QWidget()
        layout = QVBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._banner = QLabel("")
        self._banner.setWordWrap(True)
        self._banner.setTextFormat(Qt.TextFormat.RichText)
        self._banner.setStyleSheet(
            "QLabel { background: #4a2d00; color: #ffe0b2; padding: 4px 8px; }"
        )
        self._banner.linkActivated.connect(self._on_banner_link)
        self._banner.setVisible(False)
        layout.addWidget(self._banner)
        layout.addWidget(self._view, 1)
        self.setCentralWidget(central)
        self._hover_label = QLabel("")
        self.statusBar().addWidget(self._hover_label, 1)
        help_label = QLabel(
            "Left-click: identify · Right-click: details · Middle-click: open in "
            "browser · Ctrl+Z: undo"
        )
        help_label.setStyleSheet("QLabel { color: #9e9e9e; }")
        self.statusBar().addPermanentWidget(help_label)
        self.statusBar().setSizeGripEnabled(False)

        self._visible_timer = QTimer(self)
        self._visible_timer.setSingleShot(True)
        self._visible_timer.setInterval(40)
        self._visible_timer.timeout.connect(self._do_visible_work)
        self._counter_timer = QTimer(self)
        self._counter_timer.setSingleShot(True)
        self._counter_timer.setInterval(100)
        self._counter_timer.timeout.connect(self._update_counters)

        self._install_shortcuts()
        self._manager.action_changed.connect(self._on_action_changed)
        self._manager.paused.connect(self._on_manager_paused)
        self._manager.authentication_context_changed.connect(
            self._on_authentication_context_changed
        )
        self._manager.verification_completed.connect(self._on_verification_completed)

        self._restore_session()

    # ------------------------------------------------------------------
    # Toolbar
    # ------------------------------------------------------------------

    def _build_toolbar(self, state: dict) -> None:
        bar = QToolBar("Visual Bulk Identify")
        bar.setMovable(False)
        bar.setStyleSheet("QToolBar { spacing: 4px; padding: 1px; }")
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, bar)
        target = QLabel(f"  → <b>{_esc(self._config.target_taxon_name)}</b>  ")
        target.setToolTip(
            "Every identification posted from this grid is this taxon"
            + (
                f", with the comment:\n{self._config.comment}"
                if self._config.comment
                else "."
            )
        )
        bar.addWidget(target)
        self._size_slider = QSlider(Qt.Orientation.Horizontal)
        self._size_slider.setRange(MIN_THUMBNAIL_SIZE, MAX_THUMBNAIL_SIZE)
        self._size_slider.setSingleStep(10)
        self._size_slider.setPageStep(50)
        self._size_slider.setValue(self.thumbnail_size)
        self._size_slider.setFixedWidth(160)
        self._size_slider.setToolTip("Thumbnail size (Ctrl+= / Ctrl+-)")
        self._size_slider.valueChanged.connect(self._on_size_changed)
        bar.addWidget(QLabel("Size"))
        bar.addWidget(self._size_slider)
        self._hide_cb = QCheckBox("Hide completed")
        self._hide_cb.setToolTip(
            "Blank out posted, skipped and withdrawn thumbnails as of now. The "
            "grid never rearranges; toggle again to refresh."
        )
        self._hide_cb.toggled.connect(self._on_hide_toggled)
        bar.addWidget(self._hide_cb)
        bar.addSeparator()
        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setToolTip(
            "Stop starting new posts from this grid (the one being posted finishes). "
            "Clicks made while paused are queued and wait for Resume."
        )
        self._pause_btn.clicked.connect(self._toggle_pause)
        bar.addWidget(self._pause_btn)
        self._undo_btn = QPushButton("Undo")
        self._undo_btn.setToolTip(
            "Undo the most recent click (Ctrl+Z): cancels it if it has not been "
            "posted yet, or offers to withdraw the posted identification."
        )
        self._undo_btn.clicked.connect(self._undo)
        bar.addWidget(self._undo_btn)
        self._retry_btn = QPushButton("Retry failed")
        self._retry_btn.clicked.connect(self._retry_failed)
        bar.addWidget(self._retry_btn)
        self._verify_btn = QPushButton("Verify uncertain")
        self._verify_btn.setToolTip(
            "Re-read iNaturalist to settle writes whose outcome is unknown. "
            "Nothing is re-posted automatically."
        )
        self._verify_btn.clicked.connect(self._verify_uncertain)
        bar.addWidget(self._verify_btn)
        self._cancel_btn = QPushButton("Cancel pending")
        self._cancel_btn.clicked.connect(self._cancel_pending)
        bar.addWidget(self._cancel_btn)
        pending_btn = QPushButton("Pending actions…")
        pending_btn.setToolTip(
            "Open the shared Pending Identify actions window (verify, retry with "
            "acknowledged duplicate risk, or stop tracking uncertain writes)"
        )
        pending_btn.clicked.connect(lambda: self.pending_actions_requested.emit())
        bar.addWidget(pending_btn)
        self._submit_btn = QPushButton("Submit selected")
        self._submit_btn.setToolTip(
            "Post the identification to every selected thumbnail (Ctrl+Enter)"
        )
        self._submit_btn.clicked.connect(self._submit_selected)
        self._clear_sel_btn = QPushButton("Clear selection")
        self._clear_sel_btn.clicked.connect(self._clear_selection)
        if self._config.mode == MODE_SELECT:
            bar.addSeparator()
            bar.addWidget(self._submit_btn)
            bar.addWidget(self._clear_sel_btn)
        bar.addSeparator()
        self._counter_label = QLabel("")
        bar.addWidget(self._counter_label)
        if bool(state.get("hide_completed")):
            self._hide_cb.setChecked(True)

    def _install_shortcuts(self) -> None:
        QShortcut(QKeySequence.StandardKey.Undo, self, activated=self._undo)
        QShortcut(QKeySequence("Ctrl+="), self, activated=lambda: self._step_size(25))
        QShortcut(QKeySequence("Ctrl++"), self, activated=lambda: self._step_size(25))
        QShortcut(QKeySequence("Ctrl+-"), self, activated=lambda: self._step_size(-25))
        if self._config.mode == MODE_SELECT:
            QShortcut(
                QKeySequence("Ctrl+Return"), self, activated=self._submit_selected
            )
            QShortcut(QKeySequence("Escape"), self, activated=self._clear_selection)

    # ------------------------------------------------------------------
    # Session restore and page loading
    # ------------------------------------------------------------------

    def _restore_session(self) -> None:
        items = self._db.get_visual_bulk_items(self._session_key)
        rows = [
            _Row(
                obs_id=int(item["obs_id"]),
                action_id=_opt_int(item.get("action_id")),
                withdraw_action_id=_opt_int(item.get("withdraw_action_id")),
                local_state=str(item.get("local_state") or ""),
            )
            for item in items
        ]
        self._model.append(rows)
        self._reload_journal()
        queued = [
            int(row.action_id)
            for row in self._model.rows
            if row.action_id and self._row_journal_state(row) == "queued"
        ]
        if queued and not any(self._manager.is_dispatch_authorized(i) for i in queued):
            # Restored queued rows never resume on their own: the user must
            # press Resume (journal rows always restart paused).  Rows still
            # authorized (the window was reopened while they post) keep going.
            self._paused = True
        self._restore_queue = [row.obs_id for row in self._model.rows]
        self._update_pause_button()
        self._update_banner()
        self._update_counters()
        if self._restore_queue:
            self._restoring = True
            self._load_next()
        else:
            self._load_next()

    def _load_next(self) -> None:
        if self._closed or self._loading:
            return
        if not self._account_ok():
            # Page and restore reads resolve viewer-scoped filters (e.g.
            # reviewed=false) with the current token, so never read with
            # another account's credentials into this account's session.
            self._update_banner()
            return
        token = self._read_token()
        if self._restore_queue:
            # The chunk leaves the queue only once its request succeeds, so a
            # failed restore is retried (banner "Try again") instead of
            # leaving those tiles stuck on "Loading".
            chunk = self._restore_queue[:_RESTORE_CHUNK]
            job = lambda ids=chunk, t=token: (
                ids,
                fetch_observations_by_ids(self._client, ids, api_token=t),
            )
            self._start_job("restore", job)
            return
        self._restoring = False
        if self._exhausted:
            self._update_counters()
            return
        cursor = self._cursor
        config = self._config
        login = self._login
        job = lambda: fetch_stable_page(
            self._client,
            config.params,
            cursor=cursor,
            api_token=token,
            login=login,
            exclude_identified=config.exclude_identified,
        )
        self._start_job("page", job)

    def _start_job(self, kind: str, job: Callable[[], Any]) -> None:
        self._loading = True
        worker = _PageWorker(self._generation, kind, job)
        signals = worker.signals
        self._live_signals.add(signals)
        signals.finished.connect(
            lambda gen, k, payload, s=signals: self._on_job_finished(s, gen, k, payload)
        )
        signals.failed.connect(
            lambda gen, k, msg, s=signals: self._on_job_failed(s, gen, k, msg)
        )
        self._pool.start(worker)
        self._update_counters()

    def _on_job_failed(self, signals, generation: int, kind: str, message: str) -> None:
        self._live_signals.discard(signals)
        if self._closed or generation != self._generation:
            return
        self._loading = False
        self._load_error = message
        log.warning("Visual bulk %s load failed: %s", kind, message)
        self._update_banner()
        self._update_counters()

    def _on_job_finished(self, signals, generation: int, kind: str, payload) -> None:
        self._live_signals.discard(signals)
        if self._closed or generation != self._generation:
            return
        self._loading = False
        self._load_error = ""
        if kind == "restore":
            ids, observations = payload
            done = set(ids)
            self._restore_queue = [i for i in self._restore_queue if i not in done]
            by_id = {obs.obs_id: obs for obs in observations}
            for obs_id in ids:
                row = self._model.row_for(obs_id)
                if row is None:
                    continue
                row.observation = by_id.get(obs_id)
                row.unavailable = row.observation is None
                if (
                    self._config.exclude_identified
                    and row.observation is not None
                    and not row.action_id
                    and not row.withdraw_action_id
                    and user_current_identifications(row.observation, self._login)
                ):
                    self._excluded_obs.add(obs_id)
                self._refresh_status(row, touch=False)
            self._model.touch_all()
            if self._restore_scroll_obs_id:
                self._scroll_to_obs(self._restore_scroll_obs_id)
                self._restore_scroll_obs_id = 0
        else:
            page: StablePage = payload
            appended = self._db.append_visual_bulk_page(
                self._session_key,
                [obs.obs_id for obs in page.observations],
                cursor=page.next_cursor,
                exhausted=page.exhausted,
                total_results=(
                    max(self._total_results, page.total_results)
                    if self._cursor == 0
                    else self._total_results
                ),
                excluded_delta=page.excluded,
            )
            if self._cursor == 0:
                self._total_results = max(self._total_results, page.total_results)
            self._cursor = page.next_cursor
            self._exhausted = page.exhausted
            self._excluded += page.excluded
            appended_set = set(appended)
            new_rows = []
            for obs in page.observations:
                if obs.obs_id in appended_set:
                    row = _Row(obs_id=obs.obs_id, observation=obs)
                    self._refresh_status(row, touch=False)
                    new_rows.append(row)
                else:
                    existing = self._model.row_for(obs.obs_id)
                    if existing is not None and existing.observation is None:
                        existing.observation = obs
            self._model.append(new_rows)
        self._update_counters()
        self._schedule_visible_work()

    def _maybe_load_more(self) -> None:
        if self._loading or self._closed or self._load_error:
            return
        if self._restore_queue:
            self._load_next()
            return
        if self._exhausted:
            return
        _first, last = self._view.visible_range(extra_screens=2.0)
        if last >= self._model.rowCount() - 1:
            self._load_next()

    # ------------------------------------------------------------------
    # Thumbnails
    # ------------------------------------------------------------------

    @property
    def _bucket(self) -> str:
        return bucket_for_pixels(int(self.cell_size * self.devicePixelRatioF()))

    @property
    def cell_size(self) -> int:
        """Grid cell edge: the chosen size, stretched so cells fill the width."""
        return getattr(self, "_cell_size", self.thumbnail_size)

    def _compute_cell_size(self) -> int:
        width = self._view.viewport().width()
        if width <= 0:
            return self.thumbnail_size + _GAP
        # Round to the nearest column count so cells stay close to the chosen
        # size while filling the whole width (no dead margin on the right).
        columns = max(1, round(width / (self.thumbnail_size + _GAP)))
        # QListView's icon-mode layout wraps when a row of cells is exactly as
        # wide as the viewport, so leave one pixel of slack.
        return max(MIN_THUMBNAIL_SIZE, (width - 1) // columns)

    def _on_viewport_resized(self) -> None:
        if self._compute_cell_size() != self.cell_size:
            anchor = self._first_visible_obs_id()
            self._apply_grid_size()
            if anchor:
                self._scroll_to_obs(anchor)
        self._schedule_visible_work()

    def thumbnail_for(self, row: _Row):
        obs = row.observation
        if obs is None or not obs.photos:
            return None
        return self._thumbs.pixmap(obs.photos[0].photo_id, self._bucket)

    def placeholder_text(self, row: _Row) -> str:
        obs = row.observation
        if row.unavailable:
            return "unavailable"
        if obs is None:
            return "…"
        if not obs.photos:
            return "no photo"
        if self._thumbs.failed(obs.photos[0].photo_id, self._bucket):
            return "image failed"
        return "…"

    def is_hidden(self, obs_id: int) -> bool:
        return obs_id in self._hidden or obs_id in self._excluded_obs

    def _schedule_visible_work(self, *_args) -> None:
        if not self._visible_timer.isActive():
            self._visible_timer.start()

    def _do_visible_work(self) -> None:
        if self._closed:
            return
        first, last = self._view.visible_range(extra_screens=0.0)
        _pf_first, pf_last = self._view.visible_range(extra_screens=_PREFETCH_SCREENS)
        bucket = self._bucket
        wanted: set[tuple[int, str]] = set()
        rows = self._model.rows
        for index in range(first, pf_last + 1):
            row = rows[index]
            obs = row.observation
            if obs is None or not obs.photos or self.is_hidden(row.obs_id):
                continue
            photo = obs.photos[0]
            wanted.add((photo.photo_id, bucket))
            if not self._thumbs.has_exact(photo.photo_id, bucket):
                priority = 10 if index <= last else 0
                self._thumbs.request(photo, bucket, priority)
        self._thumbs.retain(wanted)
        self._maybe_load_more()

    def _on_thumbnail_ready(self, _photo_id: int) -> None:
        self._view.viewport().update()

    def _apply_grid_size(self) -> None:
        self._cell_size = self._compute_cell_size()
        cell = self._cell_size
        self._view.setGridSize(QSize(cell, cell))
        self._view.setIconSize(QSize(cell - _GAP, cell - _GAP))

    def _on_size_changed(self, value: int) -> None:
        anchor = self._first_visible_obs_id()
        self.thumbnail_size = _clamp_size(value)
        self._apply_grid_size()
        self._view.doItemsLayout()
        if anchor:
            self._scroll_to_obs(anchor)
        self._settings.update_visual_bulk_state(thumbnail_size=self.thumbnail_size)
        self._schedule_visible_work()

    def _step_size(self, delta: int) -> None:
        self._size_slider.setValue(_clamp_size(self.thumbnail_size + delta))

    def _first_visible_obs_id(self) -> int:
        first, last = self._view.visible_range()
        if last < first:
            return 0
        return self._model.rows[first].obs_id

    def _scroll_to_obs(self, obs_id: int) -> None:
        position = self._model.by_obs.get(int(obs_id))
        if position is not None:
            self._view.scrollTo(
                self._model.index(position), QAbstractItemView.ScrollHint.PositionAtTop
            )

    def _on_hide_toggled(self, checked: bool) -> None:
        # A snapshot: items completed later stay visible until the next toggle,
        # so the grid never changes underneath the pointer.
        self._hidden = (
            {
                row.obs_id
                for row in self._model.rows
                if row.status.status in COMPLETED_STATUSES and not row.selected
            }
            if checked
            else set()
        )
        self._settings.update_visual_bulk_state(hide_completed=bool(checked))
        self._view.viewport().update()
        self._schedule_visible_work()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._schedule_visible_work()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._schedule_visible_work()

    # ------------------------------------------------------------------
    # Mouse actions
    # ------------------------------------------------------------------

    def _row_at(self, index: int) -> Optional[_Row]:
        rows = self._model.rows
        return rows[index] if 0 <= index < len(rows) else None

    def _on_tile_hovered(self, index: int) -> None:
        if index == self._hover_row:
            return
        self._hover_row = index
        row = self._row_at(index)
        if row is None or row.observation is None:
            self._hover_label.setText("")
            return
        obs = row.observation
        name = obs.taxon.display_name if obs.taxon else "Unknown"
        bits = [
            f"#{obs.obs_id}",
            name,
            obs.observer_login,
            obs.observed_on,
            obs.place_guess,
        ]
        if row.status.status:
            bits.append(f"[{row.status.status}: {row.status.detail}]")
        self._hover_label.setText("  ·  ".join(b for b in bits if b))

    def _on_tile_open(self, index: int) -> None:
        row = self._row_at(index)
        if row is not None:
            open_external_url_silently(
                f"https://www.inaturalist.org/observations/{row.obs_id}"
            )

    def _on_tile_inspect(self, index: int) -> None:
        row = self._row_at(index)
        if row is None or row.observation is None:
            return
        try:
            self._open_viewer(row.observation)
        except Exception:
            log.exception("Could not open the observation viewer")
            self._message("Could not open the observation viewer.")

    def _on_tile_clicked(self, index: int, _modifiers) -> None:
        row = self._row_at(index)
        if row is None or self.is_hidden(row.obs_id):
            return
        if row.obs_id in self._refresh_failed:
            self._message(f"Re-reading #{row.obs_id} before it can be identified…")
            self._refresh_observation(row.obs_id)
            return
        if row.observation is None:
            self._message(f"#{row.obs_id} has not loaded yet.")
            return
        status = row.status.status
        if status in PENDING_STATUSES:
            # Clicking a queued tile again cancels it (per-tile undo).
            self._undo_row(row)
            return
        if status == STATUS_POSTED:
            # Clicking a posted tile offers to withdraw that identification.
            action = self._action_rows.get(row.action_id or -1)
            if action is not None:
                self._offer_withdrawal(row, action)
            return
        if status == STATUS_UNCERTAIN:
            self._resolve_uncertain(row)
            return
        if not self._account_ok():
            self._update_banner()
            self._message(f"Sign in as {self._login} to identify from this grid.")
            return
        withdrawal = self._action_rows.get(row.withdraw_action_id or -1)
        if (
            status == STATUS_FAILED
            and withdrawal is not None
            and withdrawal.get("state") in {"failed_retryable", "failed_terminal"}
        ):
            # A failed withdrawal is retried, never replaced by a new
            # identification that would drop the tile's journal references.
            self._retry_withdrawal(row, withdrawal)
            return
        if row.obs_id in self._refreshing:
            self._message(f"#{row.obs_id} is being re-read; click again in a moment.")
            return
        if self._config.mode == MODE_SELECT and row.selected:
            row.selected = False
            row.dna_confirmed = False
            self._model.touch(row.obs_id)
            self._schedule_counters()
            return
        if not self._confirm_dna_barcode(row):
            return
        if self._config.mode == MODE_SELECT:
            row.selected = True
            self._model.touch(row.obs_id)
            self._schedule_counters()
            return
        self._queue_row(row)

    def _confirm_dna_barcode(self, row: _Row) -> bool:
        """Ask before identifying an observation that has a DNA Barcode ITS."""
        obs = row.observation
        action = self._action_rows.get(row.action_id or -1)
        skipped_for_dna = (
            action is not None
            and action.get("state") == "cancelled"
            and guard_skip_reason(action.get("last_error_json")) == SKIP_DNA_BARCODE
        )
        if (
            obs is None
            or not self._config.skip_dna_barcode
            or row.dna_confirmed
            or not (observation_has_dna_barcode(obs) or skipped_for_dna)
        ):
            return True
        length = len("".join((obs.dna_barcode_its or "").split()))
        size = f" ({length} characters)" if length else ""
        current = obs.taxon.display_name if obs.taxon else "Unknown"
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("DNA-barcoded observation")
        box.setText(
            f"Observation #{obs.obs_id} ({current}) has a DNA Barcode ITS "
            f"sequence{size}."
        )
        box.setInformativeText(
            "Its identification may be backed by DNA. Are you sure you want to "
            f"identify it as {self._config.target_taxon_name}?"
        )
        box.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() != QMessageBox.StandardButton.Yes:
            self._message(f"#{obs.obs_id} was not identified.")
            return False
        row.dna_confirmed = True
        return True

    # ------------------------------------------------------------------
    # Queueing through the shared Identify action manager
    # ------------------------------------------------------------------

    def _queue_row(self, row: _Row, *, record_undo: bool = True) -> Optional[int]:
        """Journal the identification for exactly this one selected row."""
        obs = row.observation
        assert obs is not None
        existing = self._action_rows.get(row.action_id or -1)
        if (
            existing is not None
            and existing.get("state") == "failed_retryable"
            and action_matches_config(
                existing, self._config, dna_confirmed=row.dna_confirmed
            )
        ):
            # Same explicit selection, same intent: re-queue the known failure.
            # Its journaled guard already carries any DNA consent.
            self._manager.retry_definite_failures((int(existing["local_action_id"]),))
            action_id = int(existing["local_action_id"])
            row.dna_confirmed = False
        else:
            if existing is not None and existing.get("state") == "failed_retryable":
                # The session was reopened with a different comment or
                # safeguards: retire the old unposted action and journal a
                # replacement that carries the current intent.
                self._manager.cancel_unposted(int(existing["local_action_id"]))
            allowed, reason, disagreement = local_click_check(
                obs, self._config, self._login, dna_confirmed=row.dna_confirmed
            )
            if not allowed:
                row.local_state = f"{LOCAL_SKIP_PREFIX}{reason}"
                row.selected = False
                row.dna_confirmed = False
                self._db.update_visual_bulk_item(
                    self._session_key, row.obs_id, local_state=row.local_state
                )
                if record_undo:
                    self._undo_stack.append(row.obs_id)
                self._refresh_status(row)
                return None
            if not obs.uuid:
                self._message(
                    f"#{row.obs_id} has no UUID in the loaded data; reload the grid."
                )
                return None
            try:
                result = self._manager.queue_identification(
                    account_login=self._login,
                    observation_id=obs.obs_id,
                    observation_uuid=obs.uuid,
                    taxon_id=self._config.target_taxon_id,
                    body=self._config.comment,
                    disagreement=disagreement,
                    guard=self._config.guard(dna_confirmed=row.dna_confirmed),
                )
            except ValueError as exc:
                self._message(f"#{row.obs_id} could not be queued: {exc}")
                return None
            action_id = result.action_id
            # The consent is now journaled in this action's guard; a later
            # identification of this tile must ask again.
            row.dna_confirmed = False
        row.action_id = action_id
        row.withdraw_action_id = None
        row.local_state = ""
        row.selected = False
        self._action_to_obs[action_id] = row.obs_id
        self._db.update_visual_bulk_item(
            self._session_key,
            row.obs_id,
            action_id=action_id,
            withdraw_action_id=None,
            local_state="",
        )
        if record_undo:
            self._undo_stack.append(row.obs_id)
        self._reload_action(action_id)
        if not self._paused:
            self._dispatch((action_id,))
        self._refresh_status(row)
        return action_id

    def _dispatch(self, action_ids) -> None:
        ids = tuple(int(i) for i in action_ids)
        if not ids:
            return
        _authorized, rejections = self._manager.request_dispatch_actions_with_results(
            ids
        )
        if rejections:
            self._message(rejections[0].reason)
        for action_id in ids:
            self._reload_action(action_id)
        self._update_banner()

    def _submit_selected(self) -> None:
        if not self._account_ok():
            self._message(f"Sign in as {self._login} to submit.")
            return
        selected = [row for row in self._model.rows if row.selected and row.observation]
        if not selected:
            self._message("Nothing is selected.")
            return
        paused, self._paused = self._paused, True  # queue first, then authorize once
        queued: list[int] = []
        try:
            for row in selected:
                action_id = self._queue_row(row)
                if action_id is not None:
                    queued.append(action_id)
        finally:
            self._paused = paused
        if queued and not self._paused:
            self._dispatch(queued)
        self._refresh_all_statuses()
        self._message(f"Queued {len(queued)} identification(s).")

    def _clear_selection(self) -> None:
        for row in self._model.rows:
            if row.selected:
                row.selected = False
                row.dna_confirmed = False
        self._model.touch_all()
        self._schedule_counters()

    # ------------------------------------------------------------------
    # Pause / resume / retry / cancel / verify / undo
    # ------------------------------------------------------------------

    def _my_action_ids(self, states: tuple[str, ...]) -> list[int]:
        found: list[int] = []
        for row in self._model.rows:
            for action_id in (row.action_id, row.withdraw_action_id):
                action = self._action_rows.get(action_id or -1)
                if action is not None and action.get("state") in states:
                    found.append(int(action_id))
        return found

    def _toggle_pause(self) -> None:
        if self._paused:
            self._resume()
        else:
            self._paused = True
            self._manager.revoke_dispatch(self._my_action_ids(("queued",)))
            self._refresh_all_statuses()
        self._update_pause_button()
        self._update_banner()

    def _resume(self) -> None:
        if not self._account_ok():
            self._message(f"Sign in as {self._login} before resuming.")
            self._update_banner()
            return
        # Restored queued identifications may have been journaled under a
        # different comment or safeguards (the session was reopened with new
        # settings).  Never authorize those unchanged: replace each with an
        # action carrying the current configuration first.
        replaced: list[int] = []
        held: set[int] = set()
        for row in self._model.rows:
            action = self._action_rows.get(row.action_id or -1)
            if (
                action is None
                or action.get("state") != "queued"
                or str(action.get("action_type")) != "identification"
                or action_matches_config(
                    action, self._config, dna_confirmed=row.dna_confirmed
                )
            ):
                continue
            if row.observation is None:
                held.add(int(row.action_id))  # replace once it has loaded
                continue
            self._manager.cancel_unposted(int(row.action_id))
            self._reload_action(int(row.action_id))
            self._paused = True  # journal only; dispatch below in one batch
            new_id = self._queue_row(row, record_undo=False)
            if new_id is not None:
                replaced.append(new_id)
        self._paused = False
        dispatch = [i for i in self._my_action_ids(("queued",)) if i not in held]
        self._dispatch(dispatch)
        if replaced:
            self._message(
                f"{len(replaced)} queued identification(s) were re-journaled with "
                "the current comment and safeguards."
            )
        if held:
            self._message(
                f"{len(held)} queued identification(s) were made with other settings "
                "and stay paused until their observations load; press Resume again."
            )
        self._refresh_all_statuses()

    def _update_pause_button(self) -> None:
        self._pause_btn.setText("Resume" if self._paused else "Pause")

    def _on_manager_paused(self, reason: str) -> None:
        if self._closed:
            return
        queued = self._my_action_ids(("queued",))
        if queued and not any(self._manager.is_dispatch_authorized(i) for i in queued):
            if not self._paused:
                self._paused = True
                self._message(f"Paused: {reason}")
        self._update_pause_button()
        self._refresh_all_statuses()
        self._update_banner()

    def _retry_failed(self) -> None:
        if not self._account_ok():
            self._message(f"Sign in as {self._login} before retrying.")
            return
        retryable = []
        for row in self._model.rows:
            action = self._action_rows.get(row.action_id or -1)
            withdrawal = self._action_rows.get(row.withdraw_action_id or -1)
            if withdrawal is not None and withdrawal.get("state") == "failed_retryable":
                retryable.append(int(row.withdraw_action_id))
            if (
                action is None
                or str(action.get("action_type")) != "identification"
                or action.get("state") not in {"failed_retryable", "failed_terminal"}
            ):
                continue
            if action.get("state") == "failed_retryable" and action_matches_config(
                action, self._config, dna_confirmed=row.dna_confirmed
            ):
                retryable.append(int(row.action_id))
            elif row.observation is not None:
                # Terminal failures, and retryable ones journaled under a
                # different comment or safeguards, get a fresh action that
                # carries the current configuration.
                self._queue_row(row, record_undo=False)
        requeued = list(self._manager.retry_definite_failures(retryable))
        for action_id in requeued:
            self._reload_action(action_id)
        if requeued and not self._paused:
            self._dispatch(requeued)
        self._refresh_all_statuses()
        self._message("Failed identifications were re-queued.")

    def _cancel_pending(self) -> None:
        pending = self._my_action_ids(("queued", "failed_retryable"))
        if not pending:
            self._message("Nothing is pending.")
            return
        answer = QMessageBox.question(
            self,
            "Cancel pending identifications",
            f"Cancel {len(pending)} identification(s) that have not been posted yet?",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        for action_id in pending:
            self._manager.cancel_unposted(action_id)
        self._refresh_all_statuses()

    def _verify_uncertain(self) -> None:
        self._verify_queue = self._my_action_ids(("ambiguous", "submitted_unverified"))
        if not self._verify_queue:
            self._message("No uncertain writes to verify.")
            return
        self._verify_next()

    def _verify_next(self) -> None:
        while self._verify_queue:
            action_id = self._verify_queue[0]
            if self._manager.verify_again(action_id):
                self._message(
                    f"Verifying {len(self._verify_queue)} uncertain write(s)…"
                )
                return
            if self._manager.is_running:
                QTimer.singleShot(1500, self._verify_next)
                return
            self._verify_queue.pop(0)

    def _on_verification_completed(self, action_id: int, _result) -> None:
        if self._verify_queue and self._verify_queue[0] == int(action_id):
            self._verify_queue.pop(0)
            self._reload_action(action_id)
            QTimer.singleShot(0, self._verify_next)

    def _undo(self) -> None:
        while self._undo_stack:
            obs_id = self._undo_stack.pop()
            row = self._model.row_for(obs_id)
            if row is None:
                continue
            if row.local_state:
                row.local_state = ""
                self._db.update_visual_bulk_item(
                    self._session_key, obs_id, local_state=""
                )
                self._refresh_status(row)
                self._message(f"Undid the skip of #{obs_id}.")
                return
            withdrawal = self._action_rows.get(row.withdraw_action_id or -1)
            if withdrawal is not None and withdrawal.get("state") in {
                "queued",
                "failed_retryable",
            }:
                self._manager.cancel_unposted(int(withdrawal["local_action_id"]))
                self._message(f"Cancelled the withdrawal for #{obs_id}.")
                return
            action = self._action_rows.get(row.action_id or -1)
            if action is None:
                continue
            state = str(action.get("state") or "")
            if state in {"queued", "failed_retryable"}:
                self._manager.cancel_unposted(int(action["local_action_id"]))
                self._message(f"Cancelled the pending identification for #{obs_id}.")
                return
            if state == "submitting":
                self._undo_stack.append(obs_id)
                self._message(
                    f"#{obs_id} is being posted right now; undo again in a moment."
                )
                return
            if state == "confirmed" and (
                withdrawal is None or withdrawal.get("state") == "cancelled"
            ):
                self._offer_withdrawal(row, action)
                return
            if state in {"ambiguous", "submitted_unverified"}:
                self._undo_stack.append(obs_id)
                self._message(
                    f"#{obs_id}: outcome unknown. Use Verify uncertain, then undo."
                )
                return
            # cancelled (skipped by the guard) or failed_terminal: nothing to undo.
        self._message("Nothing to undo.")

    def _undo_row(self, row: _Row) -> None:
        """Cancel this tile's not-yet-posted identification or withdrawal."""
        for action_id in (row.withdraw_action_id, row.action_id):
            action = self._action_rows.get(action_id or -1)
            if action is None:
                continue
            state = str(action.get("state") or "")
            if state in {"queued", "failed_retryable"}:
                self._manager.cancel_unposted(int(action_id))
                self._message(f"Cancelled the queued action for #{row.obs_id}.")
                return
            if state == "submitting":
                self._message(
                    f"#{row.obs_id} is being posted right now; click it again once "
                    "it is posted to withdraw it."
                )
                return
        if row.selected:
            row.selected = False
            self._model.touch(row.obs_id)

    def _resolve_uncertain(self, row: _Row) -> None:
        """Verify an unknown-outcome write; never re-post it automatically."""
        for action_id in (row.withdraw_action_id, row.action_id):
            action = self._action_rows.get(action_id or -1)
            if action is None:
                continue
            state = str(action.get("state") or "")
            if state in {"ambiguous", "submitted_unverified"}:
                if self._manager.verify_again(int(action_id)):
                    self._verify_queue = [int(action_id)]
                    self._message(f"Verifying #{row.obs_id} on iNaturalist…")
                    return
                break
        answer = QMessageBox.question(
            self,
            "Outcome unknown",
            f"The write for #{row.obs_id} may have reached iNaturalist, and it "
            "could not be verified automatically just now.\n\nOpen Pending "
            "Identify actions to verify it again, retry it after acknowledging "
            "the duplicate risk, or stop tracking it?",
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.pending_actions_requested.emit()

    def _retry_withdrawal(self, row: _Row, withdrawal: dict[str, Any]) -> None:
        withdraw_id = int(withdrawal["local_action_id"])
        if withdrawal.get("state") == "failed_retryable":
            requeued = list(self._manager.retry_definite_failures((withdraw_id,)))
            self._reload_action(withdraw_id)
            if requeued and not self._paused:
                self._dispatch(requeued)
            self._refresh_status(row)
            self._message(f"#{row.obs_id}: withdrawal re-queued.")
            return
        identification = self._action_rows.get(row.action_id or -1)
        if identification is None or identification.get("state") != "confirmed":
            self._message(
                f"#{row.obs_id}: the withdrawal failed; open Pending Identify "
                "actions to review it."
            )
            return
        self._offer_withdrawal(row, identification)

    def _offer_withdrawal(self, row: _Row, action: dict[str, Any]) -> None:
        identification_uuid = str(action.get("write_response_uuid") or "")
        if not identification_uuid:
            self._message(
                f"#{row.obs_id}: the posted identification's UUID is unknown; withdraw "
                "it on iNaturalist (middle-click opens it)."
            )
            return
        withdrawal = self._action_rows.get(row.withdraw_action_id or -1)
        if withdrawal is not None and withdrawal.get("state") not in {
            "cancelled",
            "failed_terminal",
        }:
            self._message(f"#{row.obs_id} already has a withdrawal in progress.")
            return
        answer = QMessageBox.question(
            self,
            "Withdraw identification",
            f"Withdraw your identification of {self._config.target_taxon_name} on "
            f"observation #{row.obs_id}?\n\nWithdrawing does not restore an "
            "identification you had before it; that one stays withdrawn.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._undo_stack.append(row.obs_id)
            return
        if not self._account_ok():
            self._undo_stack.append(row.obs_id)
            self._message(f"Sign in as {self._login} to withdraw.")
            return
        try:
            result = self._manager.queue_withdrawal(
                account_login=self._login,
                observation_id=row.obs_id,
                observation_uuid=str(action.get("observation_uuid") or ""),
                identification_uuid=identification_uuid,
                taxon_id=self._config.target_taxon_id,
            )
        except ValueError as exc:
            self._message(f"Could not queue the withdrawal: {exc}")
            return
        withdraw_id = result.action_id
        row.withdraw_action_id = withdraw_id
        self._action_to_obs[withdraw_id] = row.obs_id
        self._db.update_visual_bulk_item(
            self._session_key, row.obs_id, withdraw_action_id=withdraw_id
        )
        self._reload_action(withdraw_id)
        if not self._paused:
            self._dispatch((withdraw_id,))
        self._refresh_status(row)

    # ------------------------------------------------------------------
    # Journal-derived status
    # ------------------------------------------------------------------

    def _reload_journal(self) -> None:
        mine: set[int] = set()
        for row in self._model.rows:
            for action_id in (row.action_id, row.withdraw_action_id):
                if action_id:
                    mine.add(int(action_id))
                    self._action_to_obs[int(action_id)] = row.obs_id
        self._action_rows = {
            int(action["local_action_id"]): action
            for action in self._manager.list_actions()
            if int(action["local_action_id"]) in mine
        }

    def _reload_action(self, action_id: int) -> None:
        for action in self._manager.actions_for_observation(
            self._action_to_obs.get(int(action_id), 0)
        ):
            if int(action["local_action_id"]) == int(action_id):
                self._action_rows[int(action_id)] = action
                return

    def _row_journal_state(self, row: _Row) -> str:
        action = self._action_rows.get(row.action_id or -1)
        return str(action.get("state") or "") if action else ""

    def _refresh_status(self, row: _Row, *, touch: bool = True) -> None:
        identification = self._action_rows.get(row.action_id or -1)
        withdrawal = self._action_rows.get(row.withdraw_action_id or -1)
        pending_id = None
        if withdrawal is not None and withdrawal.get("state") == "queued":
            pending_id = row.withdraw_action_id
        elif identification is not None and identification.get("state") == "queued":
            pending_id = row.action_id
        # Reflect the manager's real permission (another window's app-wide
        # Resume can authorize these rows too), not only this grid's flag.
        authorized = pending_id is None or self._manager.is_dispatch_authorized(
            pending_id
        )
        row.status = item_status(
            identification,
            withdrawal,
            local_state=row.local_state,
            authorized=authorized,
        )
        if touch:
            self._model.touch(row.obs_id)
            self._schedule_counters()

    def _refresh_all_statuses(self) -> None:
        for row in self._model.rows:
            self._refresh_status(row, touch=False)
        self._model.touch_all()
        self._schedule_counters()

    def _on_action_changed(self, action: dict) -> None:
        if self._closed:
            return
        try:
            action_id = int(action.get("local_action_id"))
        except (TypeError, ValueError):
            return
        obs_id = self._action_to_obs.get(action_id)
        if obs_id is None:
            return
        self._action_rows[action_id] = dict(action)
        row = self._model.row_for(obs_id)
        if row is not None:
            self._refresh_status(row)
        state = str(action.get("state") or "")
        if row is not None and (
            (
                state == "cancelled"
                and row.action_id == action_id
                and guard_skip_reason(action.get("last_error_json"))
                in _REFRESH_ON_SKIP_REASONS
            )
            or (state == "confirmed" and row.withdraw_action_id == action_id)
        ):
            # The grid's copy is stale (the guard saw newer data, or our ID was
            # just withdrawn); re-read it so a second click is checked against
            # current data.
            self._refresh_observation(obs_id)
        if state == "failed_retryable" and "authentication" in str(
            action.get("last_error_json") or ""
        ):
            self._update_banner()

    # ------------------------------------------------------------------
    # Account, banner, counters
    # ------------------------------------------------------------------

    def _refresh_observation(self, obs_id: int) -> None:
        if self._closed or obs_id in self._refreshing:
            return
        self._refreshing.add(obs_id)
        token = self._read_token()
        worker = _PageWorker(
            self._generation,
            "refresh",
            lambda ids=[obs_id], t=token: fetch_observations_by_ids(
                self._client, ids, api_token=t
            ),
        )
        signals = worker.signals
        self._live_signals.add(signals)
        signals.finished.connect(
            lambda _gen, _k, payload, s=signals, oid=obs_id: self._on_refreshed(
                s, oid, payload
            )
        )
        signals.failed.connect(
            lambda _gen, _k, msg, s=signals, oid=obs_id: self._on_refreshed(
                s, oid, None, msg
            )
        )
        self._pool.start(worker)

    def _on_refreshed(self, signals, obs_id: int, payload, error: str = "") -> None:
        self._live_signals.discard(signals)
        self._refreshing.discard(obs_id)
        if self._closed:
            return
        row = self._model.row_for(obs_id)
        if row is None:
            return
        fresh = next((obs for obs in (payload or []) if obs.obs_id == obs_id), None)
        if error or fresh is None:
            log.warning(
                "Visual bulk refresh of one observation failed: %s",
                error or "not returned",
            )
            # Keep the stale snapshot out of click checks until a re-read
            # succeeds; clicking the tile retries the read.
            self._refresh_failed.add(obs_id)
            row.unavailable = True
            self._refresh_status(row)
            return
        self._refresh_failed.discard(obs_id)
        row.observation = fresh
        row.unavailable = False
        self._refresh_status(row)

    def _account_ok(self) -> bool:
        auth = self._manager.current_authentication()
        return auth.authenticated and auth.login.casefold() == self._login.casefold()

    def _update_banner(self, *_args) -> None:
        if self._closed:
            return
        messages: list[str] = []
        if not self._account_ok():
            auth = self._manager.current_authentication()
            who = (
                f"signed in as <b>{_esc(auth.login)}</b>"
                if auth.authenticated
                else "not signed in"
            )
            messages.append(
                f"This grid posts as <b>{_esc(self._login)}</b>, but the app is {who}. "
                "Clicks are blocked. <a href='sign-in'>Sign in</a>"
            )
        if (
            self._manager.retryable_authentication_failure_count()
            and self._my_action_ids(("failed_retryable",))
        ):
            messages.append(
                "Some posts failed because the sign-in expired. "
                "<a href='sign-in'>Sign in again</a>, then press Retry failed."
            )
        paused_count = len(self._my_action_ids(("queued",))) if self._paused else 0
        if paused_count:
            messages.append(
                f"{paused_count} identification(s) are queued and paused. "
                "<a href='resume'>Resume posting</a>"
            )
        uncertain = len(self._my_action_ids(("ambiguous", "submitted_unverified")))
        if uncertain:
            messages.append(
                f"{uncertain} write(s) have an unknown outcome and will not be retried "
                "automatically. <a href='verify'>Verify them</a>"
            )
        if self._load_error:
            messages.append(
                f"Loading observations failed ({_esc(self._load_error)}). "
                "<a href='reload'>Try again</a>"
            )
        self._banner.setText(" &nbsp;·&nbsp; ".join(messages))
        self._banner.setVisible(bool(messages))

    def _on_banner_link(self, link: str) -> None:
        if link == "sign-in":
            self.sign_in_requested.emit()
        elif link == "resume":
            self._resume()
            self._update_pause_button()
        elif link == "verify":
            self._verify_uncertain()
        elif link == "reload":
            self._load_error = ""
            self._load_next()
        self._update_banner()

    def _schedule_counters(self) -> None:
        if not self._counter_timer.isActive():
            self._counter_timer.start()

    def _update_counters(self) -> None:
        if self._closed:
            return
        counts: dict[str, int] = {}
        selected = 0
        for row in self._model.rows:
            counts[row.status.status] = counts.get(row.status.status, 0) + 1
            selected += 1 if row.selected else 0
        loaded = self._model.rowCount()
        total = self._total_results
        loading = " (loading…)" if self._loading else ""
        more = "" if self._exhausted and not self._restore_queue else "+"
        parts = [
            f"{loaded}{more} shown" + (f" of ~{total:,}" if total else "") + loading
        ]
        pending = sum(counts.get(s, 0) for s in PENDING_STATUSES)
        parts.append(f"✓ {counts.get(STATUS_POSTED, 0)} posted")
        parts.append(f"… {pending} pending")
        parts.append(f"⦸ {counts.get(STATUS_SKIPPED, 0)} skipped")
        parts.append(f"✗ {counts.get(STATUS_FAILED, 0)} failed")
        if counts.get(STATUS_UNCERTAIN):
            parts.append(f"? {counts[STATUS_UNCERTAIN]} uncertain")
        if counts.get(STATUS_WITHDRAWN):
            parts.append(f"↶ {counts[STATUS_WITHDRAWN]} withdrawn")
        if self._config.mode == MODE_SELECT:
            parts.append(f"● {selected} selected")
            self._submit_btn.setText(
                f"Submit {selected} selected" if selected else "Submit selected"
            )
            self._submit_btn.setEnabled(bool(selected))
        if self._excluded:
            parts.append(f"{self._excluded} hidden (already identified)")
        queue = self._manager.action_summary()
        parts.append(f"journal queue {queue.queued + queue.submitting}")
        self._counter_label.setText("  ·  ".join(parts))
        self._retry_btn.setEnabled(bool(counts.get(STATUS_FAILED)))
        self._verify_btn.setEnabled(bool(counts.get(STATUS_UNCERTAIN)))
        self._cancel_btn.setEnabled(bool(pending))
        self._update_banner()

    def _message(self, text: str) -> None:
        self.statusBar().showMessage(text, 6000)

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    def close_for_shutdown(self) -> None:
        """Close without prompting (the application is exiting; the manager
        stops dispatching and queued rows stay in the durable journal)."""
        self._shutdown_close = True
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        authorized = [
            action_id
            for action_id in self._my_action_ids(("queued",))
            if self._manager.is_dispatch_authorized(action_id)
        ]
        if authorized and not getattr(self, "_shutdown_close", False):
            answer = QMessageBox.question(
                self,
                "Identifications still queued",
                f"{len(authorized)} identification(s) are still queued.\n\n"
                "Keep posting them after this window closes? Choose No to pause "
                "them; reopening this URL and target later lets you resume.",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.StandardButton.No:
                self._manager.revoke_dispatch(authorized)
        self._db.update_visual_bulk_session(
            self._session_key, scroll_obs_id=self._first_visible_obs_id()
        )
        self._closed = True
        self._generation += 1
        for signal_name, slot in (
            ("action_changed", self._on_action_changed),
            ("paused", self._on_manager_paused),
            ("authentication_context_changed", self._on_authentication_context_changed),
            ("verification_completed", self._on_verification_completed),
        ):
            try:
                getattr(self._manager, signal_name).disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._thumbs.shutdown()
        retire_pool(self._pool)
        super().closeEvent(event)

    def authentication_changed(self) -> None:
        """Called by the main window after sign-in/out."""
        self._on_authentication_context_changed()
        self._refresh_all_statuses()

    def _on_authentication_context_changed(self, *_args) -> None:
        if self._closed:
            return
        if self._loading:
            # Drop any in-flight page/restore read: it may have been made with
            # the previous account's token.  Nothing was committed yet, so the
            # saved cursor and restore queue simply resume from where they were.
            self._generation += 1
            self._loading = False
        self._update_banner()
        if self._account_ok() and not self._load_error:
            self._maybe_load_more()

    @property
    def session_key(self) -> str:
        return self._session_key


def _clamp_size(value) -> int:
    try:
        size = int(value)
    except (TypeError, ValueError):
        size = DEFAULT_THUMBNAIL_SIZE
    return max(MIN_THUMBNAIL_SIZE, min(MAX_THUMBNAIL_SIZE, size))


def _opt_int(value) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _esc(text: str) -> str:
    import html

    return html.escape(str(text or ""))
