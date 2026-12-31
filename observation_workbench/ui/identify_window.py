"""Separate, read-only local iNaturalist Identify window."""

from __future__ import annotations

import html
import logging
import queue
import shutil
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial

from PySide6.QtCore import (
    QEvent,
    QObject,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    Signal,
)
from PySide6.QtGui import QAction, QFont, QIcon, QKeyEvent, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTabWidget,
    QTextEdit,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.api.client import INatClient
from observation_workbench.api.parsers import parse_observation
from observation_workbench.models import StudyObservation, StudyTaxon
from observation_workbench.services import local_vision
from observation_workbench.services.action_plan import (
    ACTION_COMMENT,
    STATE_DONE,
    PlanEvaluation,
    PlannedAction,
    contains_planned_comment,
    evaluate_planned_action,
)
from observation_workbench.services.codex_identification import (
    CodexCancellation,
    CodexIdentificationConversation,
    CodexIdentificationError,
    CodexRunOptions,
    codex_models,
    default_codex_options,
    identify_with_codex,
    refine_id_with_codex,
    refine_with_codex,
)
from observation_workbench.services.identify_action_presentation import (
    IdentifyActionPresentation,
    compact_observation_action_text,
    describe_cancelled_conflicting_actions,
    describe_cancelled_opposite_actions,
    present_identify_action,
)
from observation_workbench.services.identify_actions import (
    IdentifyActionManager,
    ObservationUUIDResolution,
)
from observation_workbench.services.identify_session import (
    IdentifySession,
    IdentifySessionItem,
)
from observation_workbench.services.image_cache import ImageCache
from observation_workbench.services.local_taxonomy import shared_local_taxonomy
from observation_workbench.services.prefetcher import (
    ImageFailure,
    ImageLoadDiagnostics,
    ImagePrefetcher,
    ImageRequestMode,
)
from observation_workbench.services.visual_bulk_id import observation_has_dna_barcode
from observation_workbench.services.vision_taxonomy import (
    VisionTaxonCandidate,
    VisionTaxonResolution,
    resolve_vision_taxa,
)
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui.codex_identification_panel import (
    CodexIdentificationDialog,
    CodexIdentificationPanel,
)
from observation_workbench.ui.identify_add_id_dialog import IdentifyAddIDDialog
from observation_workbench.ui.identify_captive_dialog import IdentifyCaptiveDialog
from observation_workbench.ui.identify_comment_dialog import IdentifyCommentDialog
from observation_workbench.ui.identify_favorite_dialog import IdentifyFavoriteDialog
from observation_workbench.ui.identify_info_tab import IdentifyInfoTab
from observation_workbench.ui.identify_photo_panel import IdentifyPhotoPanel
from observation_workbench.ui.identify_plan_banner import (
    KIND_DONE,
    KIND_NOT_PLANNED,
    KIND_READY,
    KIND_SUBMITTED,
    KIND_WAITING,
    IdentifyPlanBanner,
)
from observation_workbench.ui.identify_read_error import (
    format_read_failure,
    show_safe_read_failure,
)
from observation_workbench.ui.identify_setup_dialog import IdentifySetupDialog
from observation_workbench.ui.identify_shortcuts import IdentifyShortcutsDialog
from observation_workbench.ui.mycomap_vision_family_dialog import (
    MycomapVisionFamilyDialog,
)
from observation_workbench.ui.mycomap_vision_panel import MycomapVisionPanel

log = logging.getLogger(__name__)

# Journal states in which an optimistic Add ID has definitively not been
# applied (or cannot be confirmed and will not be retried automatically), so
# the optimistic header entry is reverted and the user is notified.  The two
# cancellation states belong here as well: a cancelled row will never be
# dispatched and never produces a confirmed refresh, so without them the
# header would keep advertising a taxon the user explicitly abandoned.
_OPTIMISTIC_REVERT_STATES = frozenset(
    {
        "failed_terminal",
        "failed_retryable",
        "ambiguous",
        "cancelled",
        "tracking_cancelled",
    }
)

# Reviewed intent is reflected locally as soon as its journal row exists.  A
# definite retryable failure stays protected from duplicate entry but becomes
# visible again; the other unresolved states may still reach (or already have
# reached) iNaturalist, so they remain hidden until they resolve.
_REVIEWED_BLOCKING_STATES = frozenset(
    {"queued", "submitting", "submitted_unverified", "failed_retryable", "ambiguous"}
)
# A plan row whose action ended in one of these can be posted from the plan again.
_PLAN_RELEASED_STATES = frozenset(
    {"failed_terminal", "cancelled", "tracking_cancelled"}
)
_REVIEWED_HIDDEN_STATES = _REVIEWED_BLOCKING_STATES - {"failed_retryable"}

_DETAIL_RETRY_COOLDOWN_SECONDS = 45.0
_THUMBNAIL_EDGE = 64
_MAX_THUMBNAIL_ICONS = 600
_MISSING_DETAIL_RETRY_COOLDOWN_SECONDS = 90.0
_MAX_AUTOMATIC_DETAIL_ATTEMPTS = 2


# A plan row is judged against details at most this old; older ones are
# re-read before the pre-filled dialog opens.
PLAN_DETAIL_MAX_AGE_SECONDS = 300.0
# Plan mode reads details for this many observations ahead, in one batched
# request once this many are due (or as soon as the current or next one is),
# so P rarely waits on the network and each move doesn't cost its own read.
PLAN_LOOKAHEAD = 10
PLAN_LOOKAHEAD_BATCH = 5
# Plan sessions move quickly, so photos are fetched at least this far ahead.
PLAN_MIN_PHOTO_RADIUS = 6


class _PhaseTimer:
    """Per-phase wall-clock timer for ``--debug`` Identify profiling.

    Every method is a no-op when disabled, so navigation pays nothing for it
    outside DEBUG logging.
    """

    def __init__(self) -> None:
        self.enabled = log.isEnabledFor(logging.DEBUG)
        self._started = time.perf_counter() if self.enabled else 0.0
        self._last = self._started
        self._phases: list[str] = []

    def mark(self, phase: str) -> None:
        if not self.enabled:
            return
        now = time.perf_counter()
        self._phases.append(f"{phase}={(now - self._last) * 1000.0:.1f}")
        self._last = now

    def summary(self) -> str:
        total = (time.perf_counter() - self._started) * 1000.0
        return f"total={total:.1f}ms " + " ".join(self._phases)


class _DaemonTaskPool:
    """Small bounded daemon pool for long calls that must not delay shutdown."""

    def __init__(self, name: str, max_workers: int) -> None:
        self._tasks: queue.Queue[QRunnable] = queue.Queue()
        self._threads = [
            threading.Thread(
                target=self._run,
                name=f"{name}-{index + 1}",
                daemon=True,
            )
            for index in range(max_workers)
        ]
        for thread in self._threads:
            thread.start()

    def start(self, task: QRunnable) -> None:
        self._tasks.put(task)

    def clear(self) -> None:
        while True:
            try:
                self._tasks.get_nowait()
            except queue.Empty:
                return
            else:
                self._tasks.task_done()

    def _run(self) -> None:
        while True:
            task = self._tasks.get()
            try:
                task.run()
            finally:
                self._tasks.task_done()


# Vision calls can block for up to two minutes. Keep them off Qt's shared pool
# so image loading, detail refreshes, autocomplete, and application shutdown do
# not queue behind a burst of Vision requests. Daemon workers let an in-flight
# HTTP call finish without holding process shutdown open.
_MYCOMAP_VISION_POOL = _DaemonTaskPool("mycomap-vision", max_workers=2)
_CODEX_IDENTIFICATION_POOL = _DaemonTaskPool("codex-identification", max_workers=2)


def clear_pending_mycomap_vision_requests() -> None:
    """Discard Vision requests that have not started during application shutdown."""
    _MYCOMAP_VISION_POOL.clear()


class _DetailsSignals(QObject):
    loaded = Signal(object)
    failed = Signal(object)


class _DetailsWorker(QRunnable):
    def __init__(
        self, client: INatClient, observation_ids: tuple[int, ...], token: str
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._client = client
        self._observation_ids = observation_ids
        self._token = token
        self.signals = _DetailsSignals()

    def run(self) -> None:
        try:
            self.signals.loaded.emit(
                self._client.get_observations_by_ids(self._observation_ids, self._token)
            )
        except Exception as exc:
            self.signals.failed.emit(exc)


class _CurrentUserSignals(QObject):
    loaded = Signal(int)
    failed = Signal(object)


class _CurrentUserWorker(QRunnable):
    """Resolve the authenticated account's numeric ID for reviewed-state filtering."""

    def __init__(self, client: INatClient, token: str) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._client = client
        self._token = token
        self.signals = _CurrentUserSignals()

    def run(self) -> None:
        try:
            user_id = _extract_current_user_id(
                self._client.get_current_user(self._token)
            )
            if user_id is None:
                raise ValueError("Current user response had no numeric id")
            self.signals.loaded.emit(user_id)
        except Exception as exc:
            self.signals.failed.emit(exc)


class _MycomapVisionSignals(QObject):
    loaded = Signal(int, object)
    failed = Signal(int, object)


class _MycomapVisionWorker(QRunnable):
    """Run one Vision lookup without blocking or retaining UI objects."""

    def __init__(
        self,
        observation_id: int,
        lookup: Callable[[int], dict],
        *,
        stop_events: tuple[threading.Event, ...] = (),
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._observation_id = int(observation_id)
        self._lookup = lookup
        self._stop_events = stop_events
        self.signals = _MycomapVisionSignals()

    def run(self) -> None:
        try:
            if any(event.is_set() for event in self._stop_events):
                self.signals.failed.emit(self._observation_id, RuntimeError("Vision lookup stopped"))
                return
            result = self._lookup(self._observation_id)
            self.signals.loaded.emit(self._observation_id, result)
        except Exception as exc:
            self.signals.failed.emit(self._observation_id, exc)


class _CodexIdentificationSignals(QObject):
    finished = Signal(int, object, str)


class _CodexIdentificationWorker(QRunnable):
    def __init__(
        self,
        observation_id: int,
        task: Callable[[], CodexIdentificationConversation],
        cancelled: CodexCancellation,
    ) -> None:
        super().__init__()
        self._observation_id = observation_id
        self._task = task
        self._cancelled = cancelled
        self.signals = _CodexIdentificationSignals()

    def run(self) -> None:
        if self._cancelled.is_set():
            return
        try:
            result = self._task()
        except CodexIdentificationError as exc:
            self.signals.finished.emit(self._observation_id, None, str(exc))
        except OSError:
            self.signals.finished.emit(
                self._observation_id,
                None,
                "Could not start or prepare the Codex CLI.",
            )
        # Return the queue item even on unexpected failures.
        except Exception:  # noqa: BLE001
            self.signals.finished.emit(
                self._observation_id,
                None,
                "Could not prepare a Codex identification.",
            )
        else:
            self.signals.finished.emit(self._observation_id, result, "")


class _VisionTaxonomySignals(QObject):
    loaded = Signal(int, object)
    failed = Signal(int, object)


class _VisionTaxonomyWorker(QRunnable):
    def __init__(
        self,
        client: INatClient,
        observation_id: int,
        candidates: tuple[VisionTaxonCandidate, ...],
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._client = client
        self._observation_id = int(observation_id)
        self._candidates = candidates
        self.signals = _VisionTaxonomySignals()

    def run(self) -> None:
        try:
            resolutions = resolve_vision_taxa(self._client, self._candidates)
            self.signals.loaded.emit(self._observation_id, resolutions)
        except Exception as exc:
            self.signals.failed.emit(self._observation_id, exc)


@dataclass
class _DetailState:
    status: str = "not_requested"
    last_attempt: float = 0.0
    last_attempt_at: str = ""
    retry_after: float = 0.0
    automatic_attempts: int = 0
    diagnostic: str = ""


@dataclass(frozen=True)
class _DetailRequest:
    generation: int
    authentication_generation: int
    requested_ids: frozenset[int]
    observation_versions: tuple[tuple[int, int], ...]
    explicit: bool
    operation: str
    started_at: float = 0.0

    def version_for(self, observation_id: int) -> int:
        for candidate_id, version in self.observation_versions:
            if candidate_id == observation_id:
                return version
        return -1


@dataclass(frozen=True)
class _AgreeOperation:
    """Immutable Agree intent owned by one Identify window.

    UUID resolution may finish after navigation, another Agree attempt, or an
    authentication transition.  Every value needed for the journal payload is
    consequently captured here before the asynchronous safe read begins.
    """

    generation: int
    authentication_generation: int
    observation_id: int
    observation_uuid: str
    taxon_id: int
    taxon_display_name: str
    account_login: str


@dataclass
class _OptimisticTaxon:
    """A locally-suggested identification reflected in the header before the
    centralized confirmed refresh round-trip lands.

    ``action_id`` ties the optimistic taxon to the exact journaled Add ID
    action so that a later *failure* of that action reverts the header and
    notifies the user, while a *success* is superseded silently by the real
    confirmed refresh (or, transiently, marked as saved).
    """

    action_id: int
    taxon: StudyTaxon
    confirmed: bool = False


@dataclass(frozen=True)
class _ReviewedOperation:
    """Immutable Reviewed intent owned by one Identify window.

    Reviewed is one-way (``desired_state=True``) and carries no taxon.  Every
    value the later journal call needs is captured here before the safe UUID
    read begins, exactly as :class:`_AgreeOperation` does for Agree.
    """

    generation: int
    authentication_generation: int
    observation_id: int
    observation_uuid: str
    account_login: str


class _IdentifyShortcutFilter(QObject):
    """Route read-only Identify keys before focused child widgets consume them."""

    def __init__(self, window: "IdentifyWindow") -> None:
        super().__init__(window)
        self._window = window

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        del watched
        if event.type() not in {QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress}:
            return False
        if QApplication.activeWindow() is not self._window:
            return False
        if self._window._shortcut_should_be_suppressed():
            return False
        key_event = event
        if not isinstance(key_event, QKeyEvent):
            return False
        if not self._window._handle_identify_shortcut(
            key_event,
            execute=event.type() == QEvent.Type.KeyPress,
        ):
            return False
        event.accept()
        return True


class IdentifyWindow(QMainWindow):
    """One fixed, read-only queue with identity-safe image/detail enrichment."""

    pending_actions_requested = Signal()

    def __init__(
        self,
        session: IdentifySession,
        settings: AppSettings,
        client: INatClient,
        cache: ImageCache,
        read_auth_provider: Callable[[], str],
        parent: QWidget | None = None,
        action_manager: IdentifyActionManager | None = None,
        metadata_client: INatClient | None = None,
    ) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._session = session
        self._settings = settings
        self._client = client
        self._metadata_client = metadata_client
        self._cache = cache
        self._read_auth_provider = read_auth_provider
        self._action_manager = action_manager
        self._closed = False
        self._generation = 0
        self._detail_authentication_generation = 0
        self._identify_authentication_generation = 0
        self._observation_index = 0
        self._photo_index = 0
        self._selected_photo_id: int | None = None
        self._brightness = 0
        self._navigation_direction = 0
        self._detail_states: dict[int, _DetailState] = {
            item.observation_id: _DetailState() for item in session.items
        }
        self._observation_refresh_versions: dict[int, int] = {
            item.observation_id: 0 for item in session.items
        }
        self._detail_live_signals: set[_DetailsSignals] = set()
        self._detail_requests: dict[_DetailsSignals, _DetailRequest] = {}
        self._recent_failures: deque[tuple[str, str]] = deque(maxlen=30)
        self._background_image_failure_ids: set[int] = set()
        self._active_image_photo_ids: frozenset[int] = frozenset()
        self._thumbnail_buttons: dict[int, QPushButton] = {}
        self._thumbnail_photo_ids: tuple[int, ...] = ()
        # photo_id -> (source pixmap cacheKey, scaled icon); avoids re-scaling
        # multi-megapixel originals on the GUI thread on every revisit.
        self._thumbnail_icons: OrderedDict[int, tuple[int, QIcon, QSize]] = (
            OrderedDict()
        )
        # (photo_id, perf_counter start) while DEBUG timing a visible photo
        # that was not already in memory when it was selected.
        self._pending_image_timing: tuple[int, float] | None = None
        self._optimistic_taxa: dict[int, _OptimisticTaxon] = {}
        self._add_id_dialog: IdentifyAddIDDialog | None = None
        self._shortcuts_dialog: IdentifyShortcutsDialog | None = None
        # Last cancelled Add ID entry: (observation_id, login, taxon, body, disagree).
        self._add_id_draft: tuple[int, str, str, str, bool] | None = None
        self._comment_dialog: IdentifyCommentDialog | None = None
        self._favorite_dialog: IdentifyFavoriteDialog | None = None
        self._captive_dialog: IdentifyCaptiveDialog | None = None
        self._agree_operation_generation = 0
        self._agree_operation: _AgreeOperation | None = None
        self._agree_resolution_request_id: int | None = None
        self._reviewed_operation_generation = 0
        self._reviewed_operation: _ReviewedOperation | None = None
        self._reviewed_resolution_request_id: int | None = None
        self._local_reviewed_action_observations: dict[int, int] = {}
        self._local_reviewed_action_states: dict[int, str] = {}
        self._reviewed_refresh_pending_observation_ids: set[int] = set()
        self._local_reviewed_action_login: str | None = None
        self._current_user_id: int | None = None
        self._current_user_live_signals: set[_CurrentUserSignals] = set()
        self._vision_results: dict[int, dict] = {}
        self._vision_errors: dict[int, str] = {}
        self._vision_pending_items: dict[int, IdentifySessionItem] = {}
        self._vision_ready_ids: set[int] = set()
        self._vision_live_signals: set[_MycomapVisionSignals] = set()
        self._vision_family_results: dict[
            int, tuple[VisionTaxonResolution, ...]
        ] = {}
        self._vision_family_generations: dict[int, int] = {}
        self._vision_family_pending_generations: dict[int, int] = {}
        self._vision_family_live_signals: set[_VisionTaxonomySignals] = set()
        self._codex_results: dict[int, CodexIdentificationConversation] = {}
        # The observation each conversation is about; Refine ID needs its location.
        self._codex_observations: dict[int, StudyObservation] = {}
        self._codex_errors: dict[int, str] = {}
        self._codex_followups: set[int] = set()
        self._codex_dialog: CodexIdentificationDialog | None = None
        self._codex_live_signals: set[_CodexIdentificationSignals] = set()
        self._codex_cancelled = CodexCancellation()
        # Action-plan mode (session opened from a plan file); see
        # services/action_plan.py. Every write still goes through Add ID or
        # Comment and needs the user's Submit.
        self._action_plan = session.action_plan
        self._detail_loaded_at: dict[int, float] = {}
        self._plan_submitted: dict[int, int] = {}
        self._plan_open_after_refresh: int | None = None
        self._plan_dialog_observation: int | None = None
        self._plan_prefill: tuple[str, tuple] | None = None

        self.setWindowTitle(
            f"iNaturalist Identify — action plan “{self._action_plan.name}”"
            if self._action_plan is not None
            else "iNaturalist Identify"
        )
        # Fungal names for instant Add ID suggestions; loads/refreshes off-thread.
        self._local_taxonomy = shared_local_taxonomy(settings.cache_dir)
        self._local_taxonomy.ensure_started()
        self._prefetch = ImagePrefetcher(
            client,
            cache,
            settings.memory_cache_max_mb * 1024 * 1024,
            self,
        )
        self._prefetch.set_observations(session.observations)
        self._prefetch.image_ready_detailed.connect(self._image_ready)
        self._prefetch.image_failed_detailed.connect(self._image_failed)
        self._prefetch.image_diagnostics_changed.connect(
            self._image_diagnostics_changed
        )
        self._prefetch.request_state_changed.connect(self._image_request_state_changed)

        self._shortcut_filter = _IdentifyShortcutFilter(self)
        QApplication.instance().installEventFilter(self._shortcut_filter)
        self.destroyed.connect(lambda *_args: self._remove_shortcut_filter())

        self._build()
        if self._action_manager is not None:
            self._action_manager.action_changed.connect(self._action_manager_changed)
            self._action_manager.authentication_context_changed.connect(
                self._action_manager_authentication_changed
            )
            self._action_manager.observation_uuid_resolved.connect(
                self._agree_uuid_resolved
            )
            self._action_manager.observation_uuid_resolved.connect(
                self._reviewed_uuid_resolved
            )
            self._rebuild_local_reviewed_actions()
        self._restore_window_state()
        self._observation_index = self._initial_observation_index()
        self._show_current_observation()
        self._start_current_user_lookup()

    @property
    def should_open_maximized(self) -> bool:
        """MainWindow uses this before showing this top-level window once."""
        return not _has_saved_value(self._settings.identify_window_geometry)

    def _build(self) -> None:
        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        image_side = QWidget(self._splitter)
        image_layout = QVBoxLayout(image_side)
        image_layout.setContentsMargins(3, 3, 3, 3)

        header_row = QHBoxLayout()
        self._header = QLabel(self)
        self._header.setWordWrap(True)
        self._header.setTextFormat(Qt.TextFormat.RichText)
        header_font = QFont(self._header.font())
        header_font.setPointSize(header_font.pointSize() + 7)
        header_font.setBold(True)
        self._header.setFont(header_font)
        header_row.addWidget(self._header, 1)
        add_observations = QPushButton("Add observations…", self)
        add_observations.clicked.connect(self._open_add_observations)
        header_row.addWidget(add_observations, 0, Qt.AlignmentFlag.AlignTop)
        self._show_reviewed_checkbox = QCheckBox("Show reviewed", self)
        self._show_reviewed_checkbox.toggled.connect(self._on_show_reviewed_toggled)
        header_row.addWidget(self._show_reviewed_checkbox, 0, Qt.AlignmentFlag.AlignTop)
        image_layout.addLayout(header_row)

        self._plan_banner = IdentifyPlanBanner(self)
        self._plan_banner.apply_requested.connect(self._apply_planned_action)
        self._plan_banner.setVisible(self._action_plan is not None)
        image_layout.addWidget(self._plan_banner)

        self._pending_actions_panel = QWidget(self)
        pending_layout = QHBoxLayout(self._pending_actions_panel)
        pending_layout.setContentsMargins(4, 2, 4, 2)
        self._pending_actions_label = QLabel(self._pending_actions_panel)
        self._pending_actions_label.setWordWrap(True)
        self._pending_actions_label.setTextFormat(Qt.TextFormat.PlainText)
        pending_layout.addWidget(self._pending_actions_label, 1)
        self._view_pending_actions_button = QPushButton(
            "View pending actions…", self._pending_actions_panel
        )
        self._view_pending_actions_button.clicked.connect(
            self.pending_actions_requested.emit
        )
        pending_layout.addWidget(self._view_pending_actions_button)
        self._pending_actions_panel.hide()
        image_layout.addWidget(self._pending_actions_panel)

        self._photo_panel = IdentifyPhotoPanel(self)
        self._photo_panel.retry_requested.connect(self._retry_image)
        self._photo_panel.details_requested.connect(self._show_image_details)
        image_layout.addWidget(self._photo_panel, 1)

        self._thumbnail_scroll = QScrollArea(self)
        self._thumbnail_scroll.setWidgetResizable(False)
        self._thumbnail_scroll.setFixedHeight(82)
        self._thumbnail_body = QWidget(self._thumbnail_scroll)
        self._thumbnail_layout = QHBoxLayout(self._thumbnail_body)
        self._thumbnail_layout.setContentsMargins(2, 2, 2, 2)
        self._thumbnail_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._thumbnail_scroll.setWidget(self._thumbnail_body)
        image_layout.addWidget(self._thumbnail_scroll)

        captive_controls = QHBoxLayout()
        self._captive_button = QPushButton("Captive/Cultivated", self)
        self._captive_button.setToolTip(
            "Change your Captive/Cultivated Data Quality vote (X)"
        )
        self._captive_button.clicked.connect(self._open_captive)
        captive_controls.addWidget(self._captive_button)
        captive_controls.addStretch()
        image_layout.addLayout(captive_controls)

        self._splitter.addWidget(image_side)
        right_side = QWidget(self._splitter)
        right_layout = QVBoxLayout(right_side)
        right_layout.setContentsMargins(0, 0, 0, 0)
        self._tabs = QTabWidget(right_side)
        current_login = ""
        if self._action_manager is not None:
            snapshot = self._action_manager.current_authentication()
            current_login = snapshot.login if snapshot.authenticated else ""
        self._info_tab = IdentifyInfoTab(current_login, self._tabs)
        self._tabs.addTab(self._info_tab, "Info")
        self._refresh_button = QToolButton(self._tabs)
        self._refresh_button.setIcon(
            self.style().standardIcon(QStyle.StandardPixmap.SP_BrowserReload)
        )
        self._refresh_button.setAutoRaise(True)
        self._refresh_button.setToolTip(
            "Refresh this observation from iNaturalist (picks up changes made in a web browser)"
        )
        self._refresh_button.clicked.connect(self._refresh_current_observation)
        self._tabs.setCornerWidget(self._refresh_button, Qt.Corner.TopRightCorner)
        right_layout.addWidget(self._tabs, 1)
        self._vision_panel = MycomapVisionPanel(right_side)
        self._vision_panel.family_comparison_requested.connect(
            self._request_vision_family_comparison
        )
        self._vision_panel.id_comment_requested.connect(
            self._copy_vision_results_to_id_comment
        )
        self._vision_panel.top_name_requested.connect(self._apply_vision_top_name)
        right_layout.addWidget(self._vision_panel, 0)
        self._codex_panel = CodexIdentificationPanel(right_side)
        self._codex_panel.popout_requested.connect(self._open_codex_dialog)
        self._codex_panel.suggestion_requested.connect(self._apply_vision_top_name)
        self._codex_panel.id_comment_requested.connect(
            lambda body: self._copy_vision_results_to_id_comment(body, source="Codex")
        )
        right_layout.addWidget(self._codex_panel, 0)
        self._splitter.addWidget(right_side)
        self._splitter.setSizes([900, 300])
        self.setCentralWidget(self._splitter)

        toolbar = QToolBar(self)
        toolbar.setObjectName("identify_main_toolbar")
        self.addToolBar(toolbar)
        self._add_id_action = QAction("Add ID", self)
        self._add_id_action.setToolTip("Add a normal identification (I)")
        self._add_id_action.triggered.connect(self._open_add_id)
        toolbar.addAction(self._add_id_action)
        self._agree_action = QAction("Agree", self)
        self._agree_action.setToolTip("Agree with the observation taxon (A)")
        self._agree_action.triggered.connect(self._start_agree)
        toolbar.addAction(self._agree_action)
        self._comment_action = QAction("Comment", self)
        self._comment_action.setToolTip("Add a comment (Shift+C)")
        self._comment_action.triggered.connect(self._open_comment)
        toolbar.addAction(self._comment_action)
        self._reviewed_action = QAction("Reviewed", self)
        self._reviewed_action.setToolTip("Mark the observation reviewed (R)")
        self._reviewed_action.triggered.connect(self._mark_reviewed)
        toolbar.addAction(self._reviewed_action)
        self._favorite_action = QAction("Favorite", self)
        self._favorite_action.setToolTip("Add or remove favorite (F)")
        self._favorite_action.triggered.connect(self._open_favorite)
        toolbar.addAction(self._favorite_action)
        self._vision_action = QAction("Vision", self)
        self._vision_action.setToolTip(
            "Ask MycoMap Vision, then immediately advance (V)"
        )
        self._vision_action.triggered.connect(self._request_mycomap_vision)
        toolbar.addAction(self._vision_action)
        self._codex_action = QAction("Codex", self)
        self._codex_action.setToolTip(
            "Send observation photos and context to signed-in Codex, then advance (C)"
        )
        self._codex_action.triggered.connect(self._request_codex_identification)
        toolbar.addAction(self._codex_action)
        toolbar_spacer = QWidget(toolbar)
        toolbar_spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        toolbar.addWidget(toolbar_spacer)
        self._shortcuts_action = QAction("Keyboard shortcuts", self)
        self._shortcuts_action.setToolTip("Show all Identify keyboard shortcuts (?)")
        self._shortcuts_action.triggered.connect(self._show_shortcuts)
        toolbar.addAction(self._shortcuts_action)
        self._refresh_action_entry_availability()
        self._update_vision_action_availability()

        self._network_label = QLabel("Network: normal", self)
        self._network_details_button = QPushButton("Details…", self)
        self._network_details_button.clicked.connect(self._show_network_details)
        self._detail_retry_button = QPushButton("Retry details", self)
        self._detail_retry_button.clicked.connect(self._retry_current_details)
        self._detail_retry_button.hide()
        self.statusBar().addPermanentWidget(self._network_label)
        self.statusBar().addPermanentWidget(self._detail_retry_button)
        self.statusBar().addPermanentWidget(self._network_details_button)

    def _restore_window_state(self) -> None:
        geometry = self._settings.identify_window_geometry
        window_state = self._settings.identify_window_state
        splitter_state = self._settings.identify_splitter_state
        if _has_saved_value(geometry):
            self.restoreGeometry(geometry)
        if _has_saved_value(window_state):
            self.restoreState(window_state)
        if _has_saved_value(splitter_state):
            self._splitter.restoreState(splitter_state)
        active_tab = max(
            0, min(self._settings.identify_active_tab, self._tabs.count() - 1)
        )
        self._tabs.setCurrentIndex(active_tab)

    def _show_current_observation(self, direction: int = 0) -> None:
        if self._closed or not self._session.items:
            return
        timer = _PhaseTimer()
        self._navigation_direction = direction
        self._observation_index = max(
            0,
            min(self._observation_index, len(self._session.items) - 1),
        )
        observation = self._current_observation()
        self._photo_index = _clamp_photo_index(self._photo_index, observation.photos)
        self._selected_photo_id = (
            observation.photos[self._photo_index].photo_id
            if observation.photos
            else None
        )
        self._brightness = 0
        if self._plan_open_after_refresh != observation.obs_id:
            self._plan_open_after_refresh = None
        self._update_header()
        self._update_plan_banner()
        # Pending actions first, without rendering, so the Info tab is built
        # once below instead of once per call.
        self._update_pending_action_status(render_info=False)
        timer.mark("journal")
        self._info_tab.set_observation(observation)
        timer.mark("info")
        self._update_vision_panel(observation.obs_id)
        self._update_codex_panel(observation.obs_id)
        self._vision_ready_ids.discard(observation.obs_id)
        self._update_vision_action_availability()
        timer.mark("vision")
        self._refresh_action_entry_availability()
        timer.mark("availability")
        self._ensure_thumbnail_strip(observation)
        self._update_thumbnail_selection(scroll_selected=True)
        timer.mark("thumbs")
        image_state = self._display_selected_photo(preserve_view=False)
        timer.mark("photo")
        self._prefetch.prefetch_identify_position(
            self._observation_index,
            self._photo_index,
            self._photo_prefetch_radius(),
            direction=direction,
        )
        self._update_selected_loading_state()
        timer.mark("prefetch")
        self._load_plan_lookahead()
        self._load_nearby_details()
        self._derive_network_status()
        timer.mark("details")
        if timer.enabled:
            log.debug(
                "Identify timing: show obs=%d index=%d photos=%d image=%s %s",
                observation.obs_id,
                self._observation_index,
                len(observation.photos),
                image_state,
                timer.summary(),
            )

    def _display_selected_photo(self, *, preserve_view: bool) -> str:
        """Show the selected photo; return its cache state for debug timing."""
        self._pending_image_timing = None
        observation = self._current_observation()
        if not observation.photos or self._selected_photo_id is None:
            self._photo_panel.show_no_photo()
            return "none"
        photo = self._current_photo()
        if photo is None:
            self._photo_panel.show_no_photo()
            return "none"
        self._photo_panel.begin_photo(photo.photo_id)
        # Memory only: a disk-cached original takes tens to hundreds of ms to
        # read and decode, which would stall key handling. The focused-photo
        # prefetch request decodes it on a worker instead.
        cached = self._prefetch.get_best_memory_cached(photo.photo_id)
        if cached is not None:
            pixmap, size = cached
            self._photo_panel.set_photo(
                photo.photo_id,
                pixmap,
                size,
                preserve_view=preserve_view,
            )
        failure = self._prefetch.failure_for_photo(photo.photo_id)
        if failure is not None:
            self._photo_panel.show_failure(photo.photo_id, failure)
        elif cached is None:
            self._photo_panel.show_loading(photo.photo_id)
        diagnostics = self._prefetch.diagnostics_for_photo(photo.photo_id)
        if diagnostics is not None and diagnostics.partial_failures:
            self._photo_panel.show_partial_details(photo.photo_id)
        if cached is not None:
            return f"memory:{cached[1]}"
        if failure is not None:
            return "failed"
        if log.isEnabledFor(logging.DEBUG):
            self._pending_image_timing = (photo.photo_id, time.perf_counter())
        return "pending"

    def _update_selected_loading_state(self) -> None:
        photo = self._current_photo()
        if photo is not None and self._prefetch.is_request_in_flight(photo.photo_id):
            if (
                self._prefetch.active_request_mode(photo.photo_id)
                == ImageRequestMode.EXPLICIT_RETRY
            ):
                self._photo_panel.show_retrying(photo.photo_id)
            else:
                self._photo_panel.show_loading(photo.photo_id)

    def _update_header(self) -> None:
        observation = self._current_observation()
        optimistic = self._optimistic_taxa.get(observation.obs_id)
        if optimistic is not None:
            taxon = optimistic.taxon.display_name or "Unknown"
            marker = " · <i>saved</i>" if optimistic.confirmed else " · <i>saving…</i>"
        else:
            taxon = (
                observation.display_taxon.display_name
                if observation.display_taxon
                else "Unknown"
            )
            marker = ""
        if (
            hasattr(self, "_show_reviewed_checkbox")
            and 0 <= self._observation_index < len(self._session.items)
            and not self._is_index_visible(self._observation_index)
        ):
            # Usually shown only because nothing unreviewed remains
            # (initial-index fallback, or the last unreviewed one was just
            # reviewed). A submitted plan row can also stay on screen while
            # others still need work, so don't claim the queue is finished.
            if any(
                self._is_index_visible(i) for i in range(len(self._session.items))
            ):
                marker += " · <i>already reviewed</i>"
            else:
                marker += (
                    " · <i>already reviewed — no unreviewed observations left; "
                    "tick Show reviewed to browse</i>"
                )
        self._header.setText(
            f"{html.escape(taxon)}{marker} · {_quality_grade_html(observation.quality_grade)} · "
            f"{self._observation_index + 1} / {len(self._session.items)} · #{observation.obs_id}"
        )

    def _ensure_thumbnail_strip(self, observation) -> None:
        photo_ids = tuple(photo.photo_id for photo in observation.photos)
        if photo_ids == self._thumbnail_photo_ids:
            return
        horizontal_scroll = self._thumbnail_scroll.horizontalScrollBar().value()
        while self._thumbnail_layout.count():
            item = self._thumbnail_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._thumbnail_buttons.clear()
        self._thumbnail_photo_ids = photo_ids
        for photo_index, photo in enumerate(observation.photos):
            button = QPushButton(str(photo_index + 1), self._thumbnail_body)
            button.setFixedSize(70, 70)
            button.setIconSize(QSize(64, 64))
            button.setToolTip(f"Photo {photo_index + 1} of {len(observation.photos)}")
            button.clicked.connect(
                lambda _checked=False, photo_id=photo.photo_id: self._select_photo_id(
                    photo_id
                )
            )
            self._thumbnail_buttons[photo.photo_id] = button
            cached = self._prefetch.get_best_memory_cached(photo.photo_id)
            if cached is not None:
                self._set_thumbnail_pixmap(photo.photo_id, cached[0])
            self._thumbnail_layout.addWidget(button)
            # Children added to a visible parent are shown via a queued call;
            # until then they are excluded from sizeHint() and adjustSize()
            # would collapse the (non-resizable) strip to a few pixels.
            button.show()
        self._thumbnail_body.adjustSize()
        self._thumbnail_body.setMinimumWidth(self._thumbnail_body.sizeHint().width())
        self._thumbnail_scroll.horizontalScrollBar().setValue(horizontal_scroll)

    def _update_thumbnail_selection(self, *, scroll_selected: bool = False) -> None:
        for photo_id, button in self._thumbnail_buttons.items():
            if photo_id == self._selected_photo_id:
                button.setStyleSheet("border: 2px solid #4a90e2")
                if scroll_selected:
                    self._thumbnail_scroll.ensureWidgetVisible(button, 8, 0)
            else:
                button.setStyleSheet("")

    def _set_thumbnail_pixmap(self, photo_id: int, pixmap: QPixmap) -> None:
        button = self._thumbnail_buttons.get(photo_id)
        if button is None or pixmap.isNull():
            return
        cached_icon = self._thumbnail_icons.get(photo_id)
        if cached_icon is not None and cached_icon[0] == pixmap.cacheKey():
            self._thumbnail_icons.move_to_end(photo_id)
            _key, icon, icon_size = cached_icon
        else:
            source = pixmap
            if max(pixmap.width(), pixmap.height()) > _THUMBNAIL_EDGE * 4:
                # A cheap first pass makes the smooth pass operate on ~256px
                # instead of a full original, with no visible quality loss.
                source = pixmap.scaled(
                    _THUMBNAIL_EDGE * 4,
                    _THUMBNAIL_EDGE * 4,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.FastTransformation,
                )
            icon_pixmap = source.scaled(
                _THUMBNAIL_EDGE,
                _THUMBNAIL_EDGE,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            icon = QIcon(icon_pixmap)
            icon_size = icon_pixmap.size()
            self._thumbnail_icons[photo_id] = (pixmap.cacheKey(), icon, icon_size)
            while len(self._thumbnail_icons) > _MAX_THUMBNAIL_ICONS:
                self._thumbnail_icons.popitem(last=False)
        button.setIcon(icon)
        button.setIconSize(icon_size)

    def _select_photo_id(self, photo_id: int) -> None:
        observation = self._current_observation()
        for index, photo in enumerate(observation.photos):
            if photo.photo_id == photo_id:
                self._photo_index = index
                self._selected_photo_id = photo_id
                self._brightness = 0
                timer = _PhaseTimer()
                image_state = self._display_selected_photo(preserve_view=False)
                self._prefetch.prefetch_identify_position(
                    self._observation_index,
                    self._photo_index,
                    self._photo_prefetch_radius(),
                    direction=self._navigation_direction,
                )
                self._update_selected_loading_state()
                self._update_thumbnail_selection(scroll_selected=True)
                self._derive_network_status()
                if timer.enabled:
                    log.debug(
                        "Identify timing: photo obs=%d photo=%d image=%s %s",
                        observation.obs_id,
                        photo_id,
                        image_state,
                        timer.summary(),
                    )
                return

    def move_observation(self, delta: int) -> None:
        if not self._session.items or delta == 0:
            return
        step = 1 if delta > 0 else -1
        next_index = self._observation_index
        for _ in range(abs(delta)):
            candidate = self._next_visible_index(next_index, step)
            if candidate is None:
                break
            next_index = candidate
        if next_index == self._observation_index:
            # Silent no-ops here look like broken arrow keys, so say why.
            hidden = not self._show_reviewed_checkbox.isChecked() and any(
                not self._is_index_visible(i)
                for i in range(len(self._session.items))
            )
            direction = "next" if step > 0 else "previous"
            message = f"No {direction} observation in this queue."
            if hidden:
                message = (
                    f"No {direction} unreviewed observation. "
                    "Tick “Show reviewed” to step through reviewed ones."
                )
            self.statusBar().showMessage(message, 5000)
            return
        self._observation_index = next_index
        self._photo_index = 0
        self._selected_photo_id = None
        self._show_current_observation(direction=step)

    def _open_add_observations(self) -> None:
        if self._closed:
            return
        token = self._current_detail_read_token()
        login = ""
        if token and self._action_manager is not None:
            snapshot = self._action_manager.current_authentication()
            if snapshot.authenticated:
                login = snapshot.login
        dialog = IdentifySetupDialog(
            self._settings,
            self._client,
            token,
            self,
            metadata_client=self._metadata_client,
            login=login,
            user_id=self._current_user_id or 0,
            append_to_queue=True,
        )
        dialog.session_ready.connect(self._append_observations)
        codex_dialog = self._codex_dialog
        if codex_dialog is not None and codex_dialog.isVisible():
            codex_dialog.hide()
        else:
            codex_dialog = None
        dialog.exec()
        if codex_dialog is not None and self._codex_dialog is codex_dialog:
            codex_dialog.show()

    def _append_observations(self, loaded: IdentifySession) -> None:
        if self._closed:
            return
        known_ids = set(self._vision_pending_items)
        known_ids.update(item.observation_id for item in self._session.items)
        was_empty = not self._session.items
        added = []
        for item in loaded.items:
            observation_id = item.observation_id
            if observation_id in known_ids:
                continue
            known_ids.add(observation_id)
            added.append(item)
            self._detail_states[observation_id] = _DetailState()
            self._observation_refresh_versions[observation_id] = 0

        if not added:
            self.statusBar().showMessage(
                "These observations are already in the queue.", 8000
            )
            return
        self._session.items.extend(added)
        self._prefetch.append_observations([item.observation for item in added])
        if was_empty:
            self._observation_index = self._initial_observation_index()
            self._show_current_observation()
        else:
            self._update_header()
            self._prefetch.prefetch_identify_position(
                self._observation_index,
                self._photo_index,
                self._photo_prefetch_radius(),
                direction=self._navigation_direction,
            )
            self._load_nearby_details()
            self._derive_network_status()
        count = len(added)
        label = "observation" if count == 1 else "observations"
        self.statusBar().showMessage(f"Added {count:,} {label} to the queue.", 8000)

    def _request_mycomap_vision(self) -> None:
        if self._closed or not self._session.items:
            return
        token = self._settings.mycomap_vision_token
        if not token:
            QMessageBox.information(
                self,
                "MycoMap Vision token needed",
                "Add your Vision token under Settings → MycoMap Vision, "
                "then press V again.",
            )
            return
        item = self._session.items[self._observation_index]
        observation_id = item.observation_id
        if observation_id in self._vision_pending_items:
            return

        self._vision_results.pop(observation_id, None)
        self._vision_errors.pop(observation_id, None)
        self._vision_family_results.pop(observation_id, None)
        self._vision_family_generations[observation_id] = (
            self._vision_family_generations.get(observation_id, 0) + 1
        )
        self._vision_family_pending_generations.pop(observation_id, None)
        lookup = partial(
            local_vision.identify_inat,
            token=token,
            local=local_vision.shared_local_vision(self._settings.local_vision_folder),
            barcoded=observation_has_dna_barcode(item.observation),
        )
        worker = _MycomapVisionWorker(observation_id, lookup)
        signals = worker.signals
        self._vision_live_signals.add(signals)
        signals.loaded.connect(
            lambda loaded_id, result, source=signals: self._vision_finished(
                source, loaded_id, result=result
            )
        )
        signals.failed.connect(
            lambda failed_id, exc, source=signals: self._vision_finished(
                source, failed_id, error=exc
            )
        )

        self._defer_for_vision_lookup(item)
        _MYCOMAP_VISION_POOL.start(worker)
        self.statusBar().showMessage(
            f"MycoMap Vision is analyzing observation #{observation_id}; "
            f"{len(self._vision_pending_items)} lookup(s) running in the background.",
            8000,
        )

    def _vision_finished(
        self,
        signals: _MycomapVisionSignals,
        observation_id: int,
        *,
        result: object | None = None,
        error: object | None = None,
    ) -> None:
        self._vision_live_signals.discard(signals)
        if self._closed or observation_id not in self._vision_pending_items:
            return

        if isinstance(result, dict):
            self._vision_results[observation_id] = result
            self._vision_errors.pop(observation_id, None)
            ready_text = "results are ready"
        else:
            message = str(error or "MycoMap Vision could not answer.").strip()
            self._vision_errors[observation_id] = message
            self._vision_results.pop(observation_id, None)
            ready_text = "returned an error"

        self._complete_vision_lookup(observation_id, "MycoMap Vision", ready_text)

    def _request_codex_identification(self) -> None:
        if self._closed or not self._session.items:
            return
        item = self._session.items[self._observation_index]
        observation_id = item.observation_id
        if (
            observation_id in self._vision_pending_items
            or observation_id in self._codex_followups
        ):
            return
        photo = self._current_photo()
        if photo is None or not photo.url_square:
            self.statusBar().showMessage(
                "Select an observation photo to ask Codex.", 8000
            )
            return
        executable = shutil.which("codex")
        if executable is None:
            QMessageBox.information(
                self,
                "Codex CLI needed",
                "Install the Codex CLI on your PATH and sign in using codex login, "
                "then press C again.",
            )
            return

        task = partial(
            identify_with_codex,
            executable,
            item.observation,
            photo,
            self._client,
            self._cache,
            self._codex_cancelled,
            default_codex_options(codex_models()),
        )
        if self._codex_dialog and self._codex_dialog.observation_id == observation_id:
            self._discard_codex_dialog()
        self._codex_results.pop(observation_id, None)
        self._codex_errors.pop(observation_id, None)
        self._codex_observations[observation_id] = item.observation
        self._defer_for_vision_lookup(item)
        self._start_codex_worker(
            observation_id, task, self._codex_identification_finished
        )
        self.statusBar().showMessage(
            f"Codex is analyzing observation #{observation_id} in the background.", 8000
        )

    def _start_codex_worker(
        self,
        observation_id: int,
        task: Callable[[], CodexIdentificationConversation],
        finished: Callable[[int, CodexIdentificationConversation | None, str], None],
    ) -> None:
        worker = _CodexIdentificationWorker(observation_id, task, self._codex_cancelled)
        signals = worker.signals
        self._codex_live_signals.add(signals)

        def complete(
            loaded_id: int, result: CodexIdentificationConversation | None, error: str
        ) -> None:
            self._codex_live_signals.discard(signals)
            if not self._closed:
                finished(loaded_id, result, error)

        signals.finished.connect(complete, Qt.ConnectionType.QueuedConnection)
        _CODEX_IDENTIFICATION_POOL.start(worker)

    def _codex_identification_finished(
        self,
        observation_id: int,
        result: CodexIdentificationConversation | None,
        error: str,
    ) -> None:
        if observation_id not in self._vision_pending_items:
            return
        if result is not None:
            self._codex_results[observation_id] = result
            ready_text = "results are ready"
        else:
            self._codex_errors[observation_id] = f"{error}\n\nPress C to try again."
            ready_text = "returned an error"
        self._complete_vision_lookup(observation_id, "Codex", ready_text)

    def _open_codex_dialog(self) -> None:
        if self._closed or not self._session.items:
            return
        observation_id = self._current_observation().obs_id
        conversation = self._codex_results.get(observation_id)
        if conversation is None:
            return
        dialog = self._codex_dialog
        if dialog is None or dialog.observation_id != observation_id:
            self._discard_codex_dialog()
            dialog = CodexIdentificationDialog(observation_id, conversation, self)
            self._codex_dialog = dialog
            dialog.followup_requested.connect(self._request_codex_followup)
            dialog.refine_requested.connect(self._request_codex_refine)
            dialog.suggestion_requested.connect(self._apply_vision_top_name)
            dialog.id_comment_requested.connect(
                lambda body: self._copy_vision_results_to_id_comment(
                    body, source="Codex"
                )
            )
            dialog.set_request_state(busy=observation_id in self._codex_followups)
        dialog.set_current_observation(True)
        dialog.showNormal()
        dialog.raise_()
        dialog.activateWindow()

    def _discard_codex_dialog(self) -> None:
        if self._codex_dialog is not None:
            self._codex_dialog.close()
            self._codex_dialog.deleteLater()
            self._codex_dialog = None

    def _request_codex_followup(self, question: str, options: CodexRunOptions) -> None:
        self._start_codex_conversation_turn(
            lambda executable, conversation: partial(
                refine_with_codex,
                executable,
                conversation,
                question,
                self._client,
                self._cache,
                self._codex_cancelled,
                options,
            ),
            self._codex_followup_finished,
        )

    def _request_codex_refine(self, options: CodexRunOptions) -> None:
        dialog = self._codex_dialog
        if dialog is None:
            return
        observation = self._latest_observation(dialog.observation_id)
        if observation is None:
            return
        self._start_codex_conversation_turn(
            lambda executable, conversation: partial(
                refine_id_with_codex,
                executable,
                observation,
                conversation,
                self._client,
                self._cache,
                self._codex_cancelled,
                options,
            ),
            partial(self._codex_followup_finished, clear_question=False),
        )

    def _latest_observation(self, observation_id: int) -> StudyObservation | None:
        """The freshest copy of an observation, wherever it is in the queue.

        A refresh replaces queue items, e.g. adding public coordinates after
        Codex first ran, so prefer the queued copy over the one stored then.
        """
        pending = self._vision_pending_items.get(observation_id)
        if pending is not None:
            return pending.observation
        for item in self._session.items:
            if item.observation_id == observation_id:
                return item.observation
        return self._codex_observations.get(observation_id)

    def _start_codex_conversation_turn(
        self,
        make_task: Callable[
            [str, CodexIdentificationConversation],
            Callable[[], CodexIdentificationConversation],
        ],
        finished: Callable[[int, CodexIdentificationConversation | None, str], None],
    ) -> None:
        dialog = self._codex_dialog
        if self._closed or dialog is None:
            return
        observation_id = dialog.observation_id
        conversation = self._codex_results.get(observation_id)
        if conversation is None or observation_id in self._codex_followups:
            return
        executable = shutil.which("codex")
        if executable is None:
            dialog.set_request_state(error="Codex CLI was not found on your PATH.")
            return
        self._codex_followups.add(observation_id)
        dialog.set_request_state(busy=True)
        self._update_vision_action_availability()
        self._start_codex_worker(
            observation_id, make_task(executable, conversation), finished
        )

    def _codex_followup_finished(
        self,
        observation_id: int,
        result: CodexIdentificationConversation | None,
        error: str,
        *,
        clear_question: bool = True,
    ) -> None:
        self._codex_followups.discard(observation_id)
        if result is not None:
            self._codex_results[observation_id] = result
        dialog = self._codex_dialog
        if dialog is not None and dialog.observation_id == observation_id:
            if result is not None:
                dialog.finish_followup(result, clear_question=clear_question)
            dialog.set_request_state(error=error)
        elif error:
            self.statusBar().showMessage(
                f"Codex follow-up for observation #{observation_id} failed. {error}",
                12000,
            )
        self._update_vision_action_availability()
        if self._session.items and self._current_observation().obs_id == observation_id:
            self._update_codex_panel(observation_id)

    def _defer_for_vision_lookup(self, item: IdentifySessionItem) -> None:
        observation_id = item.observation_id
        self._vision_pending_items[observation_id] = item
        # Keep the only queue item visible when there is nowhere to advance.
        if len(self._session.items) == 1:
            self._update_vision_action_availability()
            self._update_vision_panel(observation_id)
            self._update_codex_panel(observation_id)
            return
        self._session.items.pop(self._observation_index)
        self._observation_index = min(
            self._observation_index, len(self._session.items) - 1
        )
        self._photo_index = 0
        self._selected_photo_id = None
        self._sync_vision_queue_to_prefetcher()
        self._show_current_observation(direction=1)

    def _complete_vision_lookup(
        self, observation_id: int, source: str, ready_text: str
    ) -> None:
        item = self._vision_pending_items.pop(observation_id)
        existing_index = next(
            (
                index
                for index, candidate in enumerate(self._session.items)
                if candidate.observation_id == observation_id
            ),
            None,
        )
        if existing_index is None:
            insertion_index = min(
                self._observation_index + 1, len(self._session.items)
            )
            self._session.items.insert(insertion_index, item)
            self._vision_ready_ids.add(observation_id)
            self._sync_vision_queue_to_prefetcher()
            next_text = " It is next in the Right Arrow queue."
        else:
            next_text = ""
            if existing_index == self._observation_index:
                self._update_vision_panel(observation_id)
                self._update_codex_panel(observation_id)
                self._update_vision_action_availability()

        self._update_header()
        self.statusBar().showMessage(
            f"{source} {ready_text} for observation #{observation_id}."
            f"{next_text}",
            12000,
        )

    def _sync_vision_queue_to_prefetcher(self) -> None:
        self._prefetch.reorder_observations(self._session.observations)

    def _update_vision_action_availability(self) -> None:
        available = bool(
            not self._closed
            and self._session.items
            and self._current_observation().obs_id not in self._vision_pending_items
        )
        self._vision_action.setEnabled(available)
        self._codex_action.setEnabled(
            available
            and self._current_observation().obs_id not in self._codex_followups
        )
        if self._codex_dialog is not None:
            self._codex_dialog.set_current_observation(
                bool(
                    not self._closed
                    and self._session.items
                    and self._current_observation().obs_id
                    == self._codex_dialog.observation_id
                )
            )

    def _update_codex_panel(self, observation_id: int) -> None:
        conversation = self._codex_results.get(observation_id)
        error = self._codex_errors.get(observation_id)
        if conversation is not None:
            self._codex_panel.show_result(conversation.identification)
        elif error:
            self._codex_panel.show_error(error)
        else:
            self._codex_panel.clear_result()

    def _update_vision_panel(self, observation_id: int) -> None:
        result = self._vision_results.get(observation_id)
        if result is not None:
            self._vision_panel.show_result(result)
            self._vision_panel.set_family_lookup_state(
                loading=observation_id
                in self._vision_family_pending_generations,
                ready=observation_id in self._vision_family_results,
            )
            return
        error = self._vision_errors.get(observation_id)
        if error:
            self._vision_panel.show_error(error)
            return
        self._vision_panel.clear_result()

    def _request_vision_family_comparison(self) -> None:
        if self._closed or not self._session.items:
            return
        observation_id = self._current_observation().obs_id
        cached = self._vision_family_results.get(observation_id)
        if cached is not None:
            self._show_vision_family_comparison(cached)
            return
        if observation_id in self._vision_family_pending_generations:
            return
        candidates = self._vision_panel.taxon_candidates
        if not candidates:
            return

        generation = self._vision_family_generations.get(observation_id, 0)
        self._vision_family_pending_generations[observation_id] = generation
        self._vision_panel.set_family_lookup_state(loading=True)
        worker = _VisionTaxonomyWorker(self._client, observation_id, candidates)
        signals = worker.signals
        self._vision_family_live_signals.add(signals)
        signals.loaded.connect(
            lambda loaded_id, resolutions, source=signals: (
                self._vision_family_lookup_finished(
                    source,
                    loaded_id,
                    generation,
                    resolutions=resolutions,
                )
            )
        )
        signals.failed.connect(
            lambda failed_id, exc, source=signals: (
                self._vision_family_lookup_finished(
                    source,
                    failed_id,
                    generation,
                    error=exc,
                )
            )
        )
        QThreadPool.globalInstance().start(worker)
        self.statusBar().showMessage(
            "Looking up current iNaturalist families and lineages in the background…",
            6000,
        )

    def _vision_family_lookup_finished(
        self,
        signals: _VisionTaxonomySignals,
        observation_id: int,
        generation: int,
        *,
        resolutions: object | None = None,
        error: object | None = None,
    ) -> None:
        self._vision_family_live_signals.discard(signals)
        if (
            self._vision_family_pending_generations.get(int(observation_id))
            == generation
        ):
            self._vision_family_pending_generations.pop(int(observation_id), None)
        if self._closed:
            return
        if self._vision_family_generations.get(observation_id, 0) != generation:
            return
        is_current = bool(
            self._session.items
            and self._current_observation().obs_id == observation_id
        )
        if not isinstance(resolutions, tuple) or not all(
            isinstance(item, VisionTaxonResolution) for item in resolutions
        ):
            if is_current:
                self._vision_panel.set_family_lookup_state(loading=False)
            message = str(error or "The iNaturalist taxonomy lookup failed.").strip()
            self.statusBar().showMessage(message, 10000)
            if is_current and QApplication.activeWindow() is self:
                QMessageBox.warning(self, "Family lookup failed", message)
            return

        self._vision_family_results[observation_id] = resolutions
        if is_current:
            self._vision_panel.set_family_lookup_state(loading=False, ready=True)
        if is_current and QApplication.activeWindow() is self:
            self._show_vision_family_comparison(resolutions)
        else:
            self.statusBar().showMessage(
                f"Family comparison is ready for observation #{observation_id}.",
                8000,
            )

    def _show_vision_family_comparison(
        self, resolutions: tuple[VisionTaxonResolution, ...]
    ) -> None:
        dialog = MycomapVisionFamilyDialog(resolutions, self)
        dialog.exec()

    def _copy_vision_results_to_id_comment(
        self, text: str, *, source: str = "MycoMap Vision"
    ) -> None:
        if self._closed or not self._session.items or not str(text).strip():
            return
        observation_id = self._current_observation().obs_id
        self._open_add_id()
        dialog = self._add_id_dialog
        if (
            dialog is None
            or dialog.observation_id != observation_id
            or not dialog.append_body_text(text)
        ):
            self.statusBar().showMessage(
                f"{source} results could not be added. Finish the current action, "
                "authenticate if needed, and try again.",
                8000,
            )
            return
        dialog.raise_()
        dialog.activateWindow()
        self.statusBar().showMessage(
            f"{source} results added to the identification comment.", 5000
        )

    def _apply_vision_top_name(self, taxon_name: str, comment: str) -> None:
        name = str(taxon_name or "").strip()
        if self._closed or not self._session.items or not name:
            return
        observation_id = self._current_observation().obs_id
        self._open_add_id()
        dialog = self._add_id_dialog
        if (
            dialog is None
            or dialog.observation_id != observation_id
            or not dialog.apply_vision_suggestion(name, comment)
        ):
            self.statusBar().showMessage(
                "The suggested name could not be applied. Finish the current action, "
                "authenticate if needed, and try again.",
                8000,
            )
            return
        dialog.raise_()
        dialog.activateWindow()
        self.statusBar().showMessage(
            f"Looking up the iNaturalist taxon for {name}; review it before submitting.",
            6000,
        )

    def _is_observation_reviewed(self, observation) -> bool:
        return (
            self._current_user_id is not None
            and self._current_user_id in observation.reviewed_by
        )

    def _is_observation_locally_reviewed(self, observation_id: int) -> bool:
        if observation_id in self._reviewed_refresh_pending_observation_ids:
            return True
        return any(
            stored_observation_id == observation_id
            and self._local_reviewed_action_states.get(action_id)
            in _REVIEWED_HIDDEN_STATES
            for action_id, stored_observation_id in (
                self._local_reviewed_action_observations.items()
            )
        )

    def _has_blocking_reviewed_action(self, observation_id: int) -> bool:
        if observation_id in self._reviewed_refresh_pending_observation_ids:
            return True
        return any(
            stored_observation_id == observation_id
            for stored_observation_id in (
                self._local_reviewed_action_observations.values()
            )
        )

    def _is_index_visible(self, index: int) -> bool:
        if self._session.items[index].observation_id in self._vision_ready_ids:
            return True
        if self._show_reviewed_checkbox.isChecked():
            return True
        observation = self._session.items[index].observation
        if self._is_observation_locally_reviewed(observation.obs_id):
            return False
        return not self._is_observation_reviewed(
            observation
        ) or self._plan_row_unfinished(observation)

    def _next_visible_index(self, start: int, step: int) -> int | None:
        index = start + step
        while 0 <= index < len(self._session.items):
            if self._is_index_visible(index):
                return index
            index += step
        return None

    def _initial_observation_index(self) -> int:
        if not self._session.items:
            return 0
        if self._is_index_visible(0):
            return 0
        # If nothing from index 1 onward is visible either, every item in the
        # session is reviewed; fall back to showing the first one anyway.
        candidate = self._next_visible_index(0, 1)
        return candidate if candidate is not None else 0

    def _on_show_reviewed_toggled(self, checked: bool) -> None:
        self._update_reviewed_availability()
        if self._session.items:
            self._update_header()
        if (
            checked
            or not self._session.items
            or self._is_index_visible(self._observation_index)
        ):
            return
        candidate = self._next_visible_index(self._observation_index, 1)
        if candidate is None:
            candidate = self._next_visible_index(self._observation_index, -1)
        if candidate is None:
            return
        self._observation_index = candidate
        self._photo_index = 0
        self._selected_photo_id = None
        self._show_current_observation()

    def _start_current_user_lookup(self) -> None:
        token = self._current_detail_read_token()
        if not token:
            return
        authentication_generation = self._identify_authentication_generation
        worker = _CurrentUserWorker(self._client, token)
        signals = worker.signals
        self._current_user_live_signals.add(signals)

        def is_current() -> bool:
            return (
                not self._closed
                and authentication_generation
                == self._identify_authentication_generation
                and token == self._current_detail_read_token()
            )

        def loaded(user_id: int) -> None:
            self._current_user_live_signals.discard(signals)
            if is_current():
                self._current_user_id_resolved(user_id)

        def failed(exc: object) -> None:
            self._current_user_live_signals.discard(signals)
            if is_current():
                log.debug("Identify current-user lookup failed: %s", exc)

        signals.loaded.connect(loaded)
        signals.failed.connect(failed)
        QThreadPool.globalInstance().start(worker)

    def _current_user_id_resolved(self, user_id: int) -> None:
        if self._closed:
            return
        self._current_user_id = user_id
        for item in self._session.items:
            if self._is_observation_reviewed(item.observation):
                self._reviewed_refresh_pending_observation_ids.discard(
                    item.observation_id
                )
        if not self._session.items or self._is_index_visible(self._observation_index):
            return
        candidate = self._next_visible_index(self._observation_index, 1)
        if candidate is None:
            candidate = self._next_visible_index(self._observation_index, -1)
        if candidate is None:
            # Everything is reviewed: keep the fallback view but say so.
            self._update_header()
            return
        self._observation_index = candidate
        self._photo_index = 0
        self._selected_photo_id = None
        self._show_current_observation()

    def move_photo(self, delta: int) -> None:
        observation = self._current_observation()
        if not observation.photos:
            return
        next_index = (self._photo_index + delta) % len(observation.photos)
        self._navigation_direction = 1 if delta > 0 else -1
        self._select_photo_id(observation.photos[next_index].photo_id)

    def _image_ready(
        self,
        observation_index: int,
        photo_index: int,
        observation_id: int,
        photo_id: int,
        size: str,
        pixmap: QPixmap,
    ) -> None:
        del observation_index, photo_index
        if self._closed or observation_id != self._current_observation().obs_id:
            return
        self._background_image_failure_ids.discard(photo_id)
        self._set_thumbnail_pixmap(photo_id, pixmap)
        if photo_id != self._selected_photo_id:
            self._derive_network_status()
            return
        timing = self._pending_image_timing
        if timing is not None and timing[0] == photo_id:
            self._pending_image_timing = None
            log.debug(
                "Identify timing: image obs=%d photo=%d size=%s visible after %.1fms",
                observation_id,
                photo_id,
                size,
                (time.perf_counter() - timing[1]) * 1000.0,
            )
        self._photo_panel.set_photo(
            photo_id,
            pixmap,
            size,
            preserve_view=self._photo_panel.current_photo_id == photo_id
            and self._photo_panel.has_pixmap,
        )
        diagnostics = self._prefetch.diagnostics_for_photo(photo_id)
        if diagnostics is not None and diagnostics.partial_failures:
            self._photo_panel.show_partial_details(photo_id)
        self._derive_network_status()

    def _image_failed(self, failure: ImageFailure) -> None:
        if self._closed:
            return
        self._recent_failures.append(("Image", _format_image_failure(failure)))
        if failure.photo_id == self._selected_photo_id:
            self._photo_panel.show_failure(failure.photo_id, failure)
        else:
            self._background_image_failure_ids.add(failure.photo_id)
        self._derive_network_status()

    def _retry_image(self) -> None:
        photo = self._current_photo()
        observation = self._current_observation()
        if photo is None or not self._prefetch.can_explicit_retry(photo.photo_id):
            return
        started = self._prefetch.request_photo(
            photo,
            observation.obs_id,
            self._observation_index,
            self._photo_index,
            priority=120,
            request_mode=ImageRequestMode.EXPLICIT_RETRY,
        )
        if started:
            self._photo_panel.show_retrying(photo.photo_id)
        self._derive_network_status()

    def _show_image_details(self) -> None:
        photo = self._current_photo()
        if photo is None:
            return
        diagnostics = self._prefetch.diagnostics_for_photo(photo.photo_id)
        text = _format_image_diagnostics(diagnostics)
        QMessageBox.information(self, "Image details", text)

    def _image_request_state_changed(
        self, active_count: int, active_photo_ids: object
    ) -> None:
        del active_count
        if self._closed:
            return
        self._active_image_photo_ids = (
            frozenset(
                photo_id for photo_id in active_photo_ids if isinstance(photo_id, int)
            )
            if isinstance(active_photo_ids, tuple)
            else frozenset()
        )
        self._update_selected_loading_state()
        self._derive_network_status()

    def _image_diagnostics_changed(self, photo_id: int) -> None:
        if self._closed or photo_id != self._selected_photo_id:
            return
        diagnostics = self._prefetch.diagnostics_for_photo(photo_id)
        if diagnostics is not None and diagnostics.partial_failures:
            self._photo_panel.show_partial_details(photo_id)
        self._derive_network_status()

    def _photo_prefetch_radius(self) -> int:
        radius = self._session.plan.prefetch_radius
        if self._action_plan is not None:
            radius = max(radius, PLAN_MIN_PHOTO_RADIUS)
        return radius

    def _load_plan_lookahead(self) -> None:
        """Batch-read details for the plan rows just ahead (plan mode only).

        Rows are re-read once older than half the freshness limit, so they are
        still fresh when reached and P can open without a blocking re-read.
        """
        plan = self._action_plan
        if plan is None or self._closed or not self._session.items:
            return
        now = time.monotonic()
        refresh_after = PLAN_DETAIL_MAX_AGE_SECONDS / 2
        start = self._observation_index
        end = min(len(self._session.items), start + PLAN_LOOKAHEAD + 1)
        due: list[int] = []
        for index in range(start, end):
            observation_id = self._session.items[index].observation_id
            if plan.action_for(observation_id) is None:
                continue
            state = self._detail_states.setdefault(observation_id, _DetailState())
            if state.status == "in_flight":
                continue
            if state.status in {"failed", "missing"} and not self._detail_is_eligible(
                observation_id, now
            ):
                continue
            if self._plan_details_fresh(observation_id, refresh_after):
                continue
            due.append(observation_id)
        if not due:
            return
        urgent_ids = {
            self._session.items[index].observation_id
            for index in range(start, min(end, start + 2))
        }
        if urgent_ids.intersection(due) or len(due) >= PLAN_LOOKAHEAD_BATCH:
            self._start_detail_request(
                due, explicit=False, operation="Load action plan details"
            )

    def _load_nearby_details(self) -> None:
        if not self._session.items:
            return
        start = max(0, self._observation_index - self._session.plan.prefetch_radius)
        end = min(
            len(self._session.items),
            self._observation_index + self._session.plan.prefetch_radius + 1,
        )
        now = time.monotonic()
        ids = [
            self._session.items[index].observation_id
            for index in range(start, end)
            if self._detail_is_eligible(self._session.items[index].observation_id, now)
        ]
        if ids:
            self._start_detail_request(
                ids, explicit=False, operation="Load Identify observation details"
            )

    def _detail_is_eligible(self, observation_id: int, now: float) -> bool:
        state = self._detail_states.setdefault(observation_id, _DetailState())
        if state.status == "not_requested":
            return True
        if state.status in {"complete", "in_flight"}:
            return False
        return (
            state.automatic_attempts < _MAX_AUTOMATIC_DETAIL_ATTEMPTS
            and now >= state.retry_after
        )

    def _start_detail_request(
        self,
        observation_ids: list[int],
        *,
        explicit: bool,
        operation: str,
    ) -> None:
        if self._closed:
            return
        requested_ids = frozenset(
            observation_id
            for observation_id in observation_ids
            if self._detail_states.setdefault(observation_id, _DetailState()).status
            != "in_flight"
        )
        if not requested_ids:
            return
        token = self._current_detail_read_token()
        now = time.monotonic()
        for observation_id in requested_ids:
            state = self._detail_states[observation_id]
            state.status = "in_flight"
            state.last_attempt = now
            state.last_attempt_at = datetime.now(timezone.utc).isoformat()
            state.diagnostic = ""
            if not explicit:
                state.automatic_attempts += 1

        request = _DetailRequest(
            generation=self._generation,
            authentication_generation=self._detail_authentication_generation,
            requested_ids=requested_ids,
            observation_versions=tuple(
                (
                    observation_id,
                    self._observation_refresh_versions.get(observation_id, 0),
                )
                for observation_id in sorted(requested_ids)
            ),
            explicit=explicit,
            operation=operation,
            started_at=time.perf_counter() if log.isEnabledFor(logging.DEBUG) else 0.0,
        )
        worker = _DetailsWorker(self._client, tuple(sorted(requested_ids)), token)
        signals = worker.signals
        self._detail_live_signals.add(signals)
        self._detail_requests[signals] = request

        def loaded(raw: object) -> None:
            self._detail_live_signals.discard(signals)
            self._detail_requests.pop(signals, None)
            self._details_loaded(request, raw)

        def failed(exc: Exception) -> None:
            self._detail_live_signals.discard(signals)
            self._detail_requests.pop(signals, None)
            self._details_failed(request, exc)

        signals.loaded.connect(loaded)
        signals.failed.connect(failed)
        QThreadPool.globalInstance().start(worker)
        self._derive_network_status()

    def _details_loaded(self, request: _DetailRequest, raw: object) -> None:
        if not self._is_current_detail_request(request):
            return
        timer = _PhaseTimer()
        records = raw.get("results") if isinstance(raw, dict) else []
        returned_ids: set[int] = set()
        current_id = self._current_observation().obs_id
        previous_photo_id = self._selected_photo_id

        for record in records or []:
            observation = (
                parse_observation(record) if isinstance(record, dict) else None
            )
            if observation is None or observation.obs_id not in request.requested_ids:
                continue
            if request.version_for(
                observation.obs_id
            ) != self._observation_refresh_versions.get(
                observation.obs_id,
                0,
            ):
                continue
            in_session = self._session.replace(observation)
            if not in_session:
                pending = self._vision_pending_items.get(observation.obs_id)
                if pending is None:
                    continue
                pending.observation = observation
            returned_ids.add(observation.obs_id)
            if in_session:
                self._prefetch.replace_observation(observation)
            state = self._detail_states[observation.obs_id]
            state.status = "complete"
            state.retry_after = 0.0
            state.automatic_attempts = 0
            state.diagnostic = ""
            self._detail_loaded_at[observation.obs_id] = time.monotonic()

        now = time.monotonic()
        missing_ids: set[int] = set()
        for observation_id in request.requested_ids - returned_ids:
            if request.version_for(
                observation_id
            ) != self._observation_refresh_versions.get(
                observation_id,
                0,
            ):
                continue
            state = self._detail_states[observation_id]
            state.status = "missing"
            state.retry_after = now + _MISSING_DETAIL_RETRY_COOLDOWN_SECONDS
            state.diagnostic = (
                f"Attempted at: {state.last_attempt_at}\n"
                "The detail response did not include this observation."
            )
            self._recent_failures.append(("Observation details", state.diagnostic))
            missing_ids.add(observation_id)

        if self._plan_open_after_refresh in missing_ids:
            # As in _details_failed: don't open the dialog on a later retry.
            self._plan_open_after_refresh = None
        timer.mark("parse")
        if current_id in returned_ids:
            self._reconcile_current_after_detail(previous_photo_id)
            self._current_plan_details_arrived()
            timer.mark("refresh_current")
        elif current_id in missing_ids:
            self._update_plan_banner()
        self._derive_network_status()
        if timer.enabled:
            log.debug(
                "Identify timing: details ids=%d returned=%d round_trip=%.1fms "
                "handler %s",
                len(request.requested_ids),
                len(returned_ids),
                (time.perf_counter() - request.started_at) * 1000.0
                if request.started_at
                else 0.0,
                timer.summary(),
            )

    def _details_failed(self, request: _DetailRequest, exc: Exception) -> None:
        if not self._is_current_detail_request(request):
            return
        now = time.monotonic()
        affected_ids: list[int] = []
        for observation_id in request.requested_ids:
            if request.version_for(
                observation_id
            ) != self._observation_refresh_versions.get(
                observation_id,
                0,
            ):
                continue
            state = self._detail_states[observation_id]
            state.status = "failed"
            state.retry_after = now + _DETAIL_RETRY_COOLDOWN_SECONDS
            state.diagnostic = (
                f"Attempted at: {state.last_attempt_at}\n{format_read_failure(exc)}"
            )
            affected_ids.append(observation_id)
        if not affected_ids:
            self._derive_network_status()
            return
        diagnostic = self._detail_states[affected_ids[0]].diagnostic
        self._recent_failures.append((request.operation, diagnostic))
        current_id = self._current_observation().obs_id
        if self._plan_open_after_refresh in affected_ids:
            # The plan dialog waited for this read; don't open it later on a
            # retry the user didn't ask to post from.
            self._plan_open_after_refresh = None
        if self._action_plan is not None and current_id in affected_ids:
            self._update_plan_banner()
        self._derive_network_status()
        if request.explicit and current_id in request.requested_ids:

            def retry_same_detail_read() -> None:
                self._retry_detail_request(
                    tuple(request.requested_ids), request.operation
                )

            show_safe_read_failure(
                self,
                request.operation,
                exc,
                retry_same_detail_read,
            )
        else:
            log.warning(
                "Identify detail read failed ids=%s: %s", request.requested_ids, exc
            )

    def _reconcile_current_after_detail(self, previous_photo_id: int | None) -> None:
        observation = self._current_observation()
        photo_ids = tuple(photo.photo_id for photo in observation.photos)
        collection_changed = photo_ids != self._thumbnail_photo_ids
        if previous_photo_id in photo_ids:
            self._selected_photo_id = previous_photo_id
            self._photo_index = photo_ids.index(previous_photo_id)
            selected_photo_changed = False
        elif photo_ids:
            self._photo_index = _clamp_photo_index(
                self._photo_index, observation.photos
            )
            self._selected_photo_id = photo_ids[self._photo_index]
            selected_photo_changed = True
        else:
            self._photo_index = 0
            self._selected_photo_id = None
            selected_photo_changed = previous_photo_id is not None

        self._update_header()
        self._update_pending_action_status(render_info=False)
        self._info_tab.set_observation(observation)
        self._refresh_action_entry_availability()
        self._ensure_thumbnail_strip(observation)
        self._update_thumbnail_selection(scroll_selected=selected_photo_changed)
        if selected_photo_changed:
            self._brightness = 0
            self._display_selected_photo(preserve_view=False)
            self._prefetch.prefetch_identify_position(
                self._observation_index,
                self._photo_index,
                self._photo_prefetch_radius(),
                direction=self._navigation_direction,
            )
            self._update_selected_loading_state()
        elif self._selected_photo_id is None:
            self._photo_panel.show_no_photo()
        if collection_changed and self._selected_photo_id is not None:
            self._prefetch.prefetch_identify_position(
                self._observation_index,
                self._photo_index,
                self._photo_prefetch_radius(),
                direction=self._navigation_direction,
            )
            self._update_selected_loading_state()
        # Same selected identity intentionally leaves photo/zoom/pan/brightness intact.

    def _refresh_current_observation(self) -> None:
        """Force an authoritative re-fetch of the current observation.

        Useful when the observation was changed elsewhere (e.g. in a web
        browser). Bumping the refresh version discards any in-flight stale
        result and marks this explicit fetch as authoritative; resetting the
        detail state ensures the request is issued even when the observation
        was already complete.
        """
        if self._closed or not self._session.items:
            return
        observation_id = self._current_observation().obs_id
        self._discard_detail_reads(observation_id)
        self._start_detail_request(
            [observation_id],
            explicit=True,
            operation=f"Refresh observation {observation_id}",
        )
        self._derive_network_status()

    def _discard_detail_reads(self, observation_id: int) -> None:
        """Ignore any read still in flight, so that a new one can be issued."""
        self._observation_refresh_versions[observation_id] = (
            self._observation_refresh_versions.get(observation_id, 0) + 1
        )
        state = self._detail_states.setdefault(observation_id, _DetailState())
        state.status = "not_requested"
        state.automatic_attempts = 0
        state.retry_after = 0.0
        state.diagnostic = ""

    def _retry_current_details(self) -> None:
        if self._closed or not self._session.items:
            return
        observation_id = self._current_observation().obs_id
        state = self._detail_states.setdefault(observation_id, _DetailState())
        if state.status == "in_flight":
            return
        self._retry_detail_request(
            (observation_id,),
            f"Retry details for observation {observation_id}",
        )

    def _retry_detail_request(
        self,
        observation_ids: tuple[int, ...],
        operation: str,
    ) -> None:
        if self._closed:
            return
        self._start_detail_request(
            list(observation_ids), explicit=True, operation=operation
        )

    def _derive_network_status(self) -> None:
        if self._closed or not self._session.items:
            return
        observation = self._current_observation()
        photo = self._current_photo()
        current_image_failure = (
            self._prefetch.failure_for_photo(photo.photo_id)
            if photo is not None
            else None
        )
        detail_state = self._detail_states.setdefault(
            observation.obs_id, _DetailState()
        )
        current_detail_failure = detail_state.status in {"failed", "missing"}
        current_image_loading = (
            photo is not None and self._prefetch.is_request_in_flight(photo.photo_id)
        )
        current_image_retrying = (
            photo is not None
            and self._prefetch.active_request_mode(photo.photo_id)
            == ImageRequestMode.EXPLICIT_RETRY
        )
        background_image_loading = bool(
            self._active_image_photo_ids
            - ({photo.photo_id} if photo is not None else set())
        )
        current_detail_loading = detail_state.status == "in_flight"
        background_detail_failures = any(
            state.status in {"failed", "missing"}
            and observation_id != observation.obs_id
            for observation_id, state in self._detail_states.items()
        )
        background_detail_loading = any(
            state.status == "in_flight" and observation_id != observation.obs_id
            for observation_id, state in self._detail_states.items()
        )

        if current_image_retrying:
            status = "Network: retrying current image"
        elif current_image_failure is not None:
            status = "Network: current image failed"
        elif current_detail_failure:
            status = "Network: current observation details need attention"
        elif current_image_loading or current_detail_loading:
            status = "Network: loading current observation"
        elif self._background_image_failure_ids or background_detail_failures:
            status = "Network: background failures"
        elif background_image_loading and background_detail_loading:
            status = "Network: loading nearby images and details"
        elif background_image_loading:
            status = "Network: loading nearby images"
        elif background_detail_loading:
            status = "Network: loading nearby details"
        else:
            status = "Network: normal"
        self._network_label.setText(status)
        self._detail_retry_button.setVisible(current_detail_failure)

    def _show_network_details(self) -> None:
        if not self._recent_failures:
            QMessageBox.information(
                self, "Network details", "No recent network failures."
            )
            return
        text = "\n\n".join(
            f"{label}\n{detail}" for label, detail in self._recent_failures
        )
        QMessageBox.information(self, "Recent network failures", text)

    def _handle_identify_shortcut(self, event: QKeyEvent, *, execute: bool) -> bool:
        """Recognize one Identify shortcut for ShortcutOverride or KeyPress.

        Keep ``identify_shortcut_sections()`` in ``ui/identify_shortcuts.py`` in step
        with any binding added, removed or changed here.
        """
        key = event.key()
        modifiers = event.modifiers()
        has_alt_or_meta = bool(
            modifiers
            & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)
        )
        has_shift = bool(modifiers & Qt.KeyboardModifier.ShiftModifier)

        if (
            event.text() == "?"
            or key == Qt.Key.Key_Question
            or (has_shift and key == Qt.Key.Key_Slash)
        ):
            action = self._show_shortcuts
        elif has_shift and key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            # Deliberately unbound, but consumed: otherwise a focused button
            # (e.g. the Show reviewed checkbox) would move focus on Shift+arrow.
            # Text inputs never reach here (see _shortcut_should_be_suppressed).
            action = lambda: None
        elif has_alt_or_meta and key == Qt.Key.Key_Left:
            action = lambda: self.move_photo(-1)
        elif has_alt_or_meta and key == Qt.Key.Key_Right:
            action = lambda: self.move_photo(1)
        elif has_alt_or_meta and key == Qt.Key.Key_Up:
            action = lambda: self._adjust_brightness(1)
        elif has_alt_or_meta and key == Qt.Key.Key_Down:
            action = lambda: self._adjust_brightness(-1)
        elif key == Qt.Key.Key_Left:
            action = lambda: self.move_observation(-1)
        elif key == Qt.Key.Key_Right:
            action = lambda: self.move_observation(1)
        elif key == Qt.Key.Key_Up:
            action = lambda: self.move_photo(-1)
        elif key == Qt.Key.Key_Down:
            action = lambda: self.move_photo(1)
        elif key == Qt.Key.Key_Z and not has_alt_or_meta:
            action = self._photo_panel.toggle_zoom
        elif (
            key == Qt.Key.Key_I
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if not self._can_open_add_id():
                return False
            action = self._open_add_id
        elif (
            key == Qt.Key.Key_A
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if not self._can_agree():
                return False
            action = self._start_agree
        elif (
            key == Qt.Key.Key_C
            and not has_alt_or_meta
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if has_shift:
                if not self._can_open_comment():
                    return False
                action = self._open_comment
            else:
                if event.isAutoRepeat():
                    return True
                action = self._request_codex_identification
        elif (
            key == Qt.Key.Key_R
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if not self._can_mark_reviewed():
                return False
            action = self._mark_reviewed
        elif (
            key == Qt.Key.Key_F
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if not self._can_open_favorite():
                return False
            action = self._open_favorite
        elif (
            key == Qt.Key.Key_X
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            if not self._can_open_captive():
                return False
            action = self._open_captive
        elif (
            key == Qt.Key.Key_V
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            action = self._request_mycomap_vision
        elif (
            key == Qt.Key.Key_P
            and self._action_plan is not None
            and not has_alt_or_meta
            and not has_shift
            and not bool(modifiers & Qt.KeyboardModifier.ControlModifier)
        ):
            action = self._apply_planned_action
        else:
            return False
        if execute:
            action()
        return True

    def _shortcut_should_be_suppressed(self) -> bool:
        if self._closed:
            return True
        modal = QApplication.activeModalWidget()
        if modal is not None and modal is not self:
            return True
        if self._add_id_dialog is not None and self._add_id_dialog.isVisible():
            return True
        if self._comment_dialog is not None and self._comment_dialog.isVisible():
            return True
        if self._favorite_dialog is not None and self._favorite_dialog.isVisible():
            return True
        if self._captive_dialog is not None and self._captive_dialog.isVisible():
            return True
        active_popup = getattr(QApplication, "activePopupWidget", lambda: None)()
        if active_popup is not None:
            return True
        focus = QApplication.focusWidget()
        if focus is None:
            return False
        if isinstance(
            focus,
            (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QAbstractItemView),
        ):
            return True
        combo = focus.parent()
        while combo is not None:
            if isinstance(combo, QComboBox) and combo.isEditable():
                return True
            combo = combo.parent()
        return False

    def _adjust_brightness(self, delta: int) -> None:
        if self._current_photo() is None:
            return
        self._brightness = max(-10, min(10, self._brightness + delta))
        self._photo_panel.set_brightness(self._brightness)
        sign = "+" if self._brightness > 0 else ""
        self.statusBar().showMessage(f"Brightness: {sign}{self._brightness}", 1500)

    def _show_shortcuts(self) -> None:
        dialog = self._shortcuts_dialog
        if dialog is None:
            dialog = IdentifyShortcutsDialog(self)
            dialog.destroyed.connect(self._shortcuts_dialog_destroyed)
            self._shortcuts_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _shortcuts_dialog_destroyed(self) -> None:
        self._shortcuts_dialog = None

    def apply_confirmed_observation_refresh(self, observation) -> bool:
        """Apply MainWindow's one centralized safe refresh by stable ID.

        This changes no session order. When the selected photo remains present,
        :meth:`_reconcile_current_after_detail` deliberately preserves its view
        state, including zoom, pan, and brightness.
        """
        if self._closed:
            return False
        in_session = self._session.replace(observation)
        if not in_session:
            pending = self._vision_pending_items.get(observation.obs_id)
            if pending is None:
                return False
            pending.observation = observation
        if self._is_observation_reviewed(observation):
            self._reviewed_refresh_pending_observation_ids.discard(
                observation.obs_id
            )
        # The authoritative observation now reflects the confirmed write, so
        # the optimistic placeholder is retired without any further notice.
        self._optimistic_taxa.pop(observation.obs_id, None)
        self._observation_refresh_versions[observation.obs_id] = (
            self._observation_refresh_versions.get(observation.obs_id, 0) + 1
        )
        if in_session:
            self._prefetch.replace_observation(observation)
        state = self._detail_states.setdefault(observation.obs_id, _DetailState())
        state.status = "complete"
        state.retry_after = 0.0
        state.automatic_attempts = 0
        state.diagnostic = ""
        self._detail_loaded_at[observation.obs_id] = time.monotonic()
        if in_session and observation.obs_id == self._current_observation().obs_id:
            self._reconcile_current_after_detail(self._selected_photo_id)
            self._current_plan_details_arrived()
        return True

    def _action_manager_changed(self, action: object) -> None:
        if self._closed:
            return
        self._reconcile_local_reviewed_action(action)
        self._reconcile_optimistic_taxon(action)
        self._update_pending_action_status()
        self._reconcile_plan_submission(action)

    def _rebuild_local_reviewed_actions(self) -> None:
        """Rebuild current-account unresolved Reviewed overlays from the journal."""
        self._local_reviewed_action_observations.clear()
        self._local_reviewed_action_states.clear()
        if self._action_manager is None:
            self._reviewed_refresh_pending_observation_ids.clear()
            self._local_reviewed_action_login = None
            return
        snapshot = self._action_manager.current_authentication()
        login = (
            str(snapshot.login or "").strip().casefold()
            if snapshot.authenticated
            else None
        )
        if login != self._local_reviewed_action_login:
            self._reviewed_refresh_pending_observation_ids.clear()
        self._local_reviewed_action_login = login
        if not snapshot.authenticated:
            return
        for action in self._action_manager.list_actions():
            if not self._reviewed_action_matches_account(action, snapshot.login):
                continue
            state = str(action.get("state") or "")
            if state not in _REVIEWED_BLOCKING_STATES:
                continue
            action_id = _coerce_int(action.get("local_action_id"))
            observation_id = _coerce_int(action.get("observation_id"))
            if action_id is None or observation_id is None:
                continue
            self._local_reviewed_action_observations[action_id] = observation_id
            self._local_reviewed_action_states[action_id] = state

    def _reconcile_local_reviewed_action(self, action: object) -> None:
        """Track one Reviewed row and keep its observation out of the queue."""
        if not isinstance(action, dict):
            return
        action_id = _coerce_int(action.get("local_action_id"))
        observation_id = _coerce_int(action.get("observation_id"))
        if action_id is None or observation_id is None:
            return
        was_tracked = action_id in self._local_reviewed_action_observations
        self._local_reviewed_action_observations.pop(action_id, None)
        self._local_reviewed_action_states.pop(action_id, None)
        snapshot = (
            self._action_manager.current_authentication()
            if self._action_manager is not None
            else None
        )
        if (
            snapshot is None
            or not snapshot.authenticated
            or not self._reviewed_action_matches_account(action, snapshot.login)
        ):
            return
        state = str(action.get("state") or "")
        if state in _REVIEWED_BLOCKING_STATES:
            self._local_reviewed_action_observations[action_id] = observation_id
            self._local_reviewed_action_states[action_id] = state
        elif state == "confirmed" and was_tracked:
            self._reviewed_refresh_pending_observation_ids.add(observation_id)
        if (
            self._session.items
            and not self._show_reviewed_checkbox.isChecked()
            and self._current_observation().obs_id == observation_id
            and not self._is_index_visible(self._observation_index)
        ):
            self._move_to_nearest_visible_observation()
        self._update_reviewed_availability()

    @staticmethod
    def _reviewed_action_matches_account(action: dict, login: str) -> bool:
        return bool(
            str(action.get("action_type") or "") == "reviewed"
            and bool(action.get("desired_state"))
            and str(action.get("account_login") or "").strip().casefold()
            == str(login or "").strip().casefold()
        )

    def _move_to_nearest_visible_observation(self) -> None:
        if not self._session.items:
            return
        candidate = self._next_visible_index(self._observation_index, 1)
        if candidate is None:
            candidate = self._next_visible_index(self._observation_index, -1)
        if candidate is None:
            return
        self._observation_index = candidate
        self._photo_index = 0
        self._selected_photo_id = None
        self._show_current_observation()

    def _reconcile_optimistic_taxon(self, action: object) -> None:
        """Resolve an optimistic header entry when its journaled action changes.

        Success is left in place (the confirmed refresh replaces it with real
        data); a definite failure, an unretryable ambiguity, or a rejection
        reverts the header to the authoritative taxon and notifies the user.
        """
        if not isinstance(action, dict):
            return
        action_id = _coerce_int(action.get("local_action_id"))
        observation_id = _coerce_int(action.get("observation_id"))
        if action_id is None or observation_id is None:
            return
        optimistic = self._optimistic_taxa.get(observation_id)
        if optimistic is None or optimistic.action_id != action_id:
            return
        state = str(action.get("state") or "")
        if state == "confirmed":
            # The write reached iNaturalist; keep showing the suggested taxon
            # until the centralized refresh swaps in authoritative data, but
            # drop the in-flight marker so the header no longer reads "saving".
            if not optimistic.confirmed:
                optimistic.confirmed = True
                if (
                    self._session.items
                    and self._current_observation().obs_id == observation_id
                ):
                    self._update_header()
            return
        if state in _OPTIMISTIC_REVERT_STATES:
            self._optimistic_taxa.pop(observation_id, None)
            if (
                self._session.items
                and self._current_observation().obs_id == observation_id
            ):
                self._update_header()
            self._notify_optimistic_reverted(observation_id, optimistic.taxon, state)

    def _notify_optimistic_reverted(
        self, observation_id: int, taxon: StudyTaxon, state: str
    ) -> None:
        taxon_name = (taxon.display_name or "your identification").strip()
        if state == "tracking_cancelled":
            # Local tracking was stopped for a row whose write may already
            # exist on iNaturalist, so this must not claim it was not applied.
            self.statusBar().showMessage(
                f"Displayed taxon reverted: local tracking of your ID of {taxon_name} "
                f"on observation #{observation_id} was cancelled, so it can no longer "
                "be confirmed here. It may or may not exist on iNaturalist.",
                12000,
            )
            return
        if state == "cancelled":
            reason = "you cancelled it before it was sent"
        elif state == "ambiguous":
            reason = (
                "the submission outcome could not be confirmed; it may or may "
                "not have been recorded"
            )
        elif state == "failed_terminal":
            reason = "iNaturalist rejected it"
        else:  # failed_retryable
            reason = "it could not be submitted (for example, a network issue)"
        self.statusBar().showMessage(
            f"Displayed taxon reverted: your ID of {taxon_name} on observation "
            f"#{observation_id} was not applied because {reason}. "
            "See Pending Identify Actions.",
            12000,
        )

    def _action_manager_authentication_changed(self) -> None:
        # Action banners and the current-ID marker never retain the login that
        # happened to be supplied when this read-only window was constructed.
        self._identify_authentication_generation += 1
        if self._closed:
            return
        # A P press waiting for details belonged to the previous sign-in.
        self._plan_open_after_refresh = None
        if self._agree_operation is not None:
            self._cancel_agree_for_authentication_change()
        if self._reviewed_operation is not None:
            self._cancel_reviewed_for_authentication_change()
        self._rebuild_local_reviewed_actions()
        self._current_user_id = None
        self._start_current_user_lookup()
        self._invalidate_detail_authentication_context()
        if self._action_manager is not None:
            snapshot = self._action_manager.current_authentication()
            self._info_tab.set_login(snapshot.login if snapshot.authenticated else "")
        self._refresh_action_entry_availability()
        if (
            self._session.items
            and not self._show_reviewed_checkbox.isChecked()
            and not self._is_index_visible(self._observation_index)
        ):
            self._move_to_nearest_visible_observation()
        if self._session.items:
            self._update_pending_action_status(render_info=False)
            self._info_tab.set_observation(self._current_observation())
        else:
            self._update_pending_action_status()
        # Any invalidated details in the current prefetch range restart under
        # the current account, or unauthenticated after logout.
        self._load_nearby_details()
        self._update_plan_banner()
        self._derive_network_status()

    def _action_entry_busy(self) -> bool:
        """Return whether Add ID, Agree, Comment, Reviewed, Favorite, or Captive/Cultivated is collecting intent.

        At most one of these six may actively collect or prepare user
        intent in a given Identify window at a time.  This governs only the
        entry phase: an already-journaled action still being dispatched by
        the application-scoped manager does not count as busy here.
        """
        return bool(
            self._add_id_dialog is not None
            or self._comment_dialog is not None
            or self._agree_operation is not None
            or self._reviewed_operation is not None
            or self._favorite_dialog is not None
            or self._captive_dialog is not None
        )

    def _refresh_action_entry_availability(self) -> None:
        """Recompute Add ID, Agree, Comment, Reviewed, Favorite, and Captive/Cultivated availability together."""
        self._update_add_id_availability()
        self._update_agree_availability()
        self._update_comment_availability()
        self._update_reviewed_availability()
        self._update_favorite_availability()
        self._update_captive_availability()

    def _update_add_id_availability(self) -> None:
        if not hasattr(self, "_add_id_action"):
            return
        if self._closed:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Identify action management is unavailable.")
            return
        if not self._session.items:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("No observation is displayed.")
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("This observation has no stable numeric ID.")
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Authenticate to add an identification.")
            return
        if self._add_id_dialog is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Add ID is already open.")
            return
        if self._agree_operation is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Agree is being prepared locally.")
            return
        if self._comment_dialog is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Comment is currently open.")
            return
        if self._reviewed_operation is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Reviewed is being prepared locally.")
            return
        if self._favorite_dialog is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Favorite is currently open.")
            return
        if self._captive_dialog is not None:
            self._add_id_action.setEnabled(False)
            self._add_id_action.setToolTip("Captive/Cultivated is currently open.")
            return
        self._add_id_action.setEnabled(self._can_open_add_id())
        self._add_id_action.setToolTip(
            f"Add a normal identification as {snapshot.login} (I)"
        )

    def _can_open_add_id(self) -> bool:
        """Return whether this window can safely open the Add ID dialog.

        A tracked ``_add_id_dialog`` pointer means Add ID still owns the
        action-entry slot even when ``isVisible()`` is false during close or
        deferred deletion, so a hidden/closing dialog blocks entry exactly
        like a visible one until its ``destroyed`` callback clears it.
        """
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        return self._positive_numeric_id(observation.obs_id) is not None

    def _can_agree(self) -> bool:
        """Return whether this window can safely capture an Agree operation."""
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            return False
        taxon = observation.taxon
        return (
            taxon is not None and self._positive_numeric_id(taxon.taxon_id) is not None
        )

    def _can_open_comment(self) -> bool:
        """Return whether this window can safely open the Comment dialog."""
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        return self._positive_numeric_id(observation.obs_id) is not None

    def _update_agree_availability(self) -> None:
        if not hasattr(self, "_agree_action"):
            return
        if self._closed:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Identify action management is unavailable.")
            return
        if self._agree_operation is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Agree is being prepared locally.")
            return
        if self._add_id_dialog is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Add ID is currently open.")
            return
        if self._comment_dialog is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Comment is currently open.")
            return
        if self._reviewed_operation is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Reviewed is being prepared locally.")
            return
        if self._favorite_dialog is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Favorite is currently open.")
            return
        if self._captive_dialog is not None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("Captive/Cultivated is currently open.")
            return
        if not self._session.items:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("No observation is displayed.")
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip(
                "Authenticate to agree with the observation taxon."
            )
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip("This observation has no stable numeric ID.")
            return
        taxon = observation.taxon
        if taxon is None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip(
                "This observation has no current taxon to agree with."
            )
            return
        if self._positive_numeric_id(taxon.taxon_id) is None:
            self._agree_action.setEnabled(False)
            self._agree_action.setToolTip(
                "The observation taxon has no valid numeric ID to agree with."
            )
            return
        taxon_name = str(
            taxon.display_name or taxon.name or "observation taxon"
        ).strip()
        self._agree_action.setEnabled(True)
        self._agree_action.setToolTip(
            f"Agree with {taxon_name} as {snapshot.login} (A)"
        )

    def _update_comment_availability(self) -> None:
        if not hasattr(self, "_comment_action"):
            return
        if self._closed:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip(
                "Identify action management is unavailable."
            )
            return
        if self._comment_dialog is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Comment is already open.")
            return
        if self._add_id_dialog is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Add ID is currently open.")
            return
        if self._agree_operation is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Agree is being prepared locally.")
            return
        if self._reviewed_operation is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Reviewed is being prepared locally.")
            return
        if self._favorite_dialog is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Favorite is currently open.")
            return
        if self._captive_dialog is not None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Captive/Cultivated is currently open.")
            return
        if not self._session.items:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("No observation is displayed.")
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip(
                "This observation has no stable numeric ID."
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._comment_action.setEnabled(False)
            self._comment_action.setToolTip("Authenticate to add a comment.")
            return
        self._comment_action.setEnabled(True)
        self._comment_action.setToolTip(f"Add a comment as {snapshot.login} (Shift+C)")

    def _can_mark_reviewed(self) -> bool:
        """Return whether this window can safely capture a Reviewed operation."""
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        observation_id = self._positive_numeric_id(observation.obs_id)
        return bool(
            observation_id is not None
            and not self._is_observation_reviewed(observation)
            and not self._has_blocking_reviewed_action(observation_id)
        )

    def _update_reviewed_availability(self) -> None:
        if not hasattr(self, "_reviewed_action"):
            return
        if self._closed:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip(
                "Identify action management is unavailable."
            )
            return
        if self._reviewed_operation is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Reviewed is being prepared locally.")
            return
        if self._add_id_dialog is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Add ID is currently open.")
            return
        if self._comment_dialog is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Comment is currently open.")
            return
        if self._agree_operation is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Agree is being prepared locally.")
            return
        if self._favorite_dialog is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Favorite is currently open.")
            return
        if self._captive_dialog is not None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("Captive/Cultivated is currently open.")
            return
        if not self._session.items:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip("No observation is displayed.")
            return
        observation = self._current_observation()
        observation_id = self._positive_numeric_id(observation.obs_id)
        if observation_id is None:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip(
                "This observation has no stable numeric ID."
            )
            return
        if self._is_observation_reviewed(observation):
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip(
                "This observation is already marked reviewed for the current account."
            )
            return
        if self._has_blocking_reviewed_action(observation_id):
            self._reviewed_action.setEnabled(False)
            if observation_id in self._reviewed_refresh_pending_observation_ids:
                message = "Reviewed is confirmed and awaiting its observation refresh."
            else:
                states = {
                    self._local_reviewed_action_states[action_id]
                    for action_id, stored_observation_id in (
                        self._local_reviewed_action_observations.items()
                    )
                    if stored_observation_id == observation_id
                }
                message = (
                    "Reviewed needs attention in Pending Identify Actions."
                    if "failed_retryable" in states
                    else "Reviewed is already saved locally and awaiting completion."
                )
            self._reviewed_action.setToolTip(message)
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._reviewed_action.setEnabled(False)
            self._reviewed_action.setToolTip(
                "Authenticate to mark this observation reviewed."
            )
            return
        self._reviewed_action.setEnabled(True)
        tooltip = f"Mark this observation reviewed as {snapshot.login} (R)"
        if not self._show_reviewed_checkbox.isChecked():
            tooltip = f"{tooltip}; then go to the next observation"
        self._reviewed_action.setToolTip(tooltip)

    def _can_open_favorite(self) -> bool:
        """Return whether this window can safely open the Favorite dialog."""
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        return self._positive_numeric_id(observation.obs_id) is not None

    def _update_favorite_availability(self) -> None:
        if not hasattr(self, "_favorite_action"):
            return
        if self._closed:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip(
                "Identify action management is unavailable."
            )
            return
        if self._favorite_dialog is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Favorite is already open.")
            return
        if self._add_id_dialog is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Add ID is currently open.")
            return
        if self._comment_dialog is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Comment is currently open.")
            return
        if self._agree_operation is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Agree is being prepared locally.")
            return
        if self._reviewed_operation is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Reviewed is being prepared locally.")
            return
        if self._captive_dialog is not None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("Captive/Cultivated is currently open.")
            return
        if not self._session.items:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip("No observation is displayed.")
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip(
                "This observation has no stable numeric ID."
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._favorite_action.setEnabled(False)
            self._favorite_action.setToolTip(
                "Authenticate to add or remove this observation from favorites."
            )
            return
        self._favorite_action.setEnabled(True)
        self._favorite_action.setToolTip(
            f"Add or remove this observation from favorites as {snapshot.login} (F)"
        )

    def _can_open_captive(self) -> bool:
        """Return whether this window can safely open the Captive/Cultivated dialog."""
        if (
            self._closed
            or self._action_manager is None
            or not self._session.items
            or self._action_entry_busy()
        ):
            return False
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            return False
        observation = self._current_observation()
        return self._positive_numeric_id(observation.obs_id) is not None

    def _update_captive_availability(self) -> None:
        if not hasattr(self, "_captive_button"):
            return
        if self._closed:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Identify window is closing.")
            return
        if self._action_manager is None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip(
                "Identify action management is unavailable."
            )
            return
        if self._captive_dialog is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Captive/Cultivated is already open.")
            return
        if self._add_id_dialog is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Add ID is currently open.")
            return
        if self._comment_dialog is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Comment is currently open.")
            return
        if self._agree_operation is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Agree is being prepared locally.")
            return
        if self._reviewed_operation is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Reviewed is being prepared locally.")
            return
        if self._favorite_dialog is not None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("Favorite is currently open.")
            return
        if not self._session.items:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip("No observation is displayed.")
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip(
                "This observation has no stable numeric ID."
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._captive_button.setEnabled(False)
            self._captive_button.setToolTip(
                "Authenticate to change your Captive/Cultivated vote."
            )
            return
        self._captive_button.setEnabled(True)
        self._captive_button.setToolTip(
            f"Change your Captive/Cultivated Data Quality vote as {snapshot.login} (X)"
        )

    def _start_agree(self) -> None:
        """Capture Agree intent and begin only the safe UUID-resolution read."""
        if self._closed or self._action_manager is None or not self._session.items:
            self._update_agree_availability()
            return
        if self._action_entry_busy():
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_agree_availability()
            self.statusBar().showMessage(
                "Authenticate to agree with the observation taxon. No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        observation_id = self._positive_numeric_id(observation.obs_id)
        if observation_id is None:
            self._update_agree_availability()
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local Agree action was created.",
                6000,
            )
            return
        taxon = observation.taxon
        if taxon is None:
            self._update_agree_availability()
            self.statusBar().showMessage(
                "This observation has no current taxon to agree with. No local action was created.",
                6000,
            )
            return
        taxon_id = self._positive_numeric_id(taxon.taxon_id)
        if taxon_id is None:
            self._update_agree_availability()
            self.statusBar().showMessage(
                "The observation taxon has no valid numeric ID. No local action was created.",
                6000,
            )
            return

        # Capture every value used by the later journal operation now.  In
        # particular, neither UUID completion nor navigation ever reads a
        # later observation or derives taxon identity from presentation text.
        self._agree_operation_generation += 1
        operation = _AgreeOperation(
            generation=self._agree_operation_generation,
            authentication_generation=self._identify_authentication_generation,
            observation_id=observation_id,
            observation_uuid=str(observation.uuid or ""),
            taxon_id=taxon_id,
            taxon_display_name=str(taxon.display_name or taxon.name or "").strip(),
            account_login=str(snapshot.login or "").strip(),
        )
        self._agree_operation = operation
        self._agree_resolution_request_id = None
        self._refresh_action_entry_availability()
        self.statusBar().showMessage(
            "Resolving the observation identity before saving Agree locally…"
        )
        try:
            request_id = self._action_manager.resolve_observation_uuid(
                operation.observation_id,
                operation.observation_uuid,
            )
        except Exception:
            if self._is_active_agree_operation(operation):
                self._clear_agree_operation()
                self.statusBar().showMessage(
                    "The observation identity could not be prepared. "
                    "No local action was created or authorized.",
                    8000,
                )
            return
        if self._is_active_agree_operation(operation):
            self._agree_resolution_request_id = int(request_id)

    def _agree_uuid_resolved(self, resolution: object) -> None:
        """Journal the immutable Agree intent only for its exact UUID result."""
        if self._closed or self._action_manager is None:
            return
        operation = self._agree_operation
        request_id = self._agree_resolution_request_id
        if operation is None or request_id is None:
            return
        if not isinstance(resolution, ObservationUUIDResolution):
            return
        if (
            not self._is_active_agree_operation(operation)
            or resolution.request_id != request_id
            or resolution.observation_id != operation.observation_id
        ):
            return
        if (
            operation.authentication_generation
            != self._identify_authentication_generation
        ):
            self._cancel_agree_for_authentication_change()
            return
        if not resolution.resolved:
            self._clear_agree_operation()
            self.statusBar().showMessage(
                "Unable to resolve the observation identity. "
                "No local action was created or authorized.",
                8000,
            )
            return
        if not self._agree_is_ready_to_journal(operation, resolution):
            # The only mutable context required by Agree is authentication;
            # explain that race specifically and leave the window usable.
            self._cancel_agree_for_authentication_change()
            return
        try:
            result = self._action_manager.queue_identification(
                account_login=operation.account_login,
                observation_id=operation.observation_id,
                observation_uuid=resolution.observation_uuid,
                taxon_id=operation.taxon_id,
                body="",
            )
        except Exception:
            self._clear_agree_operation()
            self.statusBar().showMessage(
                "Agree could not be saved locally. No local action was created or authorized.",
                8000,
            )
            return

        if result.inserted_action_id is not None:
            action_id = int(result.inserted_action_id)
            self._clear_agree_operation()
            self._agree_journaled(
                action_id, operation.observation_id, operation.taxon_display_name
            )
            return
        if result.duplicate_action_id is not None:
            duplicate_id = int(result.duplicate_action_id)
            self._clear_agree_operation()
            self._show_pending_actions_access(
                f"An equivalent unresolved identification exists locally as action #{duplicate_id}."
            )
            self.statusBar().showMessage(
                "An equivalent unresolved identification already exists locally "
                f"as action #{duplicate_id}. No new action was created or authorized.",
                10000,
            )
            return
        self._clear_agree_operation()
        self.statusBar().showMessage(
            "Agree could not be saved locally. No local action was created or authorized.",
            8000,
        )

    def _agree_is_ready_to_journal(
        self,
        operation: _AgreeOperation,
        resolution: ObservationUUIDResolution,
    ) -> bool:
        """Check immutable operation correlation and live authentication at commit."""
        snapshot = (
            self._action_manager.current_authentication()
            if self._action_manager
            else None
        )
        return bool(
            self._is_active_agree_operation(operation)
            and self._agree_resolution_request_id == resolution.request_id
            and resolution.observation_id == operation.observation_id
            and operation.authentication_generation
            == self._identify_authentication_generation
            and snapshot is not None
            and snapshot.authenticated
            and self._same_login(snapshot.login, operation.account_login)
            and operation.observation_id > 0
            and operation.taxon_id > 0
        )

    def _agree_journaled(
        self,
        action_id: int,
        observation_id: int,
        taxon_display_name: str = "",
    ) -> None:
        """Advance once after commit, then authorize only this new local row."""
        if self._closed or self._action_manager is None:
            return
        if (
            self._settings.identify_advance_after_identification
            and self._session.items
            and self._current_observation().obs_id == int(observation_id)
            and self._observation_index < len(self._session.items) - 1
        ):
            self.move_observation(1)
        if self._action_manager.request_dispatch(int(action_id)):
            label = f" with {taxon_display_name}" if taxon_display_name else ""
            self.statusBar().showMessage(
                f"Agree{label} saved locally as action #{int(action_id)}; authorized for submission.",
                5000,
            )
            return
        self._show_pending_actions_access(
            f"Agree action #{int(action_id)} was saved locally but remains paused."
        )
        self.statusBar().showMessage(
            f"Agree action #{int(action_id)} was saved locally but remains paused. "
            "Review Pending Identify Actions if needed.",
            10000,
        )

    def _cancel_agree_for_authentication_change(self) -> None:
        if self._agree_operation is None:
            return
        self._clear_agree_operation()
        self.statusBar().showMessage(
            "Agree was cancelled before journaling because authentication changed. "
            "No local action was created or authorized.",
            10000,
        )

    def _clear_agree_operation(self) -> None:
        self._agree_operation = None
        self._agree_resolution_request_id = None
        self._refresh_action_entry_availability()

    def _is_active_agree_operation(self, operation: _AgreeOperation) -> bool:
        return bool(
            not self._closed
            and self._agree_operation == operation
            and self._agree_operation_generation == operation.generation
        )

    def _mark_reviewed(self) -> None:
        """Capture Reviewed intent and begin only the safe UUID-resolution read.

        Reviewed is one-way (``desired_state=True``, empty payload). When
        reviewed observations are hidden, advance as soon as the immutable
        intent has been durably journaled, without waiting for network
        submission or verification.
        """
        if self._closed or self._action_manager is None or not self._session.items:
            self._update_reviewed_availability()
            return
        if self._action_entry_busy():
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_reviewed_availability()
            self.statusBar().showMessage(
                "Authenticate to mark this observation reviewed. No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        observation_id = self._positive_numeric_id(observation.obs_id)
        if observation_id is None:
            self._update_reviewed_availability()
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local Reviewed action was created.",
                6000,
            )
            return
        if self._is_observation_reviewed(observation):
            self._update_reviewed_availability()
            self.statusBar().showMessage(
                "This observation is already marked reviewed. "
                "No duplicate action was created.",
                6000,
            )
            return
        if self._has_blocking_reviewed_action(observation_id):
            self._update_reviewed_availability()
            self.statusBar().showMessage(
                "Reviewed is already saved locally for this observation. "
                "No duplicate action was created.",
                6000,
            )
            return

        # Capture every value used by the later journal operation now, exactly
        # as Agree does: neither UUID completion nor navigation ever reads a
        # later observation or a later authenticated login.
        self._reviewed_operation_generation += 1
        operation = _ReviewedOperation(
            generation=self._reviewed_operation_generation,
            authentication_generation=self._identify_authentication_generation,
            observation_id=observation_id,
            observation_uuid=str(observation.uuid or ""),
            account_login=str(snapshot.login or "").strip(),
        )
        self._reviewed_operation = operation
        self._reviewed_resolution_request_id = None
        self._refresh_action_entry_availability()
        self.statusBar().showMessage(
            "Resolving the observation identity before saving Reviewed locally…"
        )
        try:
            request_id = self._action_manager.resolve_observation_uuid(
                operation.observation_id,
                operation.observation_uuid,
            )
        except Exception:
            if self._is_active_reviewed_operation(operation):
                self._clear_reviewed_operation()
                self.statusBar().showMessage(
                    "The observation identity could not be prepared. "
                    "No local action was created or authorized.",
                    8000,
                )
            return
        if self._is_active_reviewed_operation(operation):
            self._reviewed_resolution_request_id = int(request_id)

    def _reviewed_uuid_resolved(self, resolution: object) -> None:
        """Journal the immutable Reviewed intent only for its exact UUID result."""
        if self._closed or self._action_manager is None:
            return
        operation = self._reviewed_operation
        request_id = self._reviewed_resolution_request_id
        if operation is None or request_id is None:
            return
        if not isinstance(resolution, ObservationUUIDResolution):
            return
        if (
            not self._is_active_reviewed_operation(operation)
            or resolution.request_id != request_id
            or resolution.observation_id != operation.observation_id
        ):
            return
        if (
            operation.authentication_generation
            != self._identify_authentication_generation
        ):
            self._cancel_reviewed_for_authentication_change()
            return
        if not resolution.resolved:
            self._clear_reviewed_operation()
            self.statusBar().showMessage(
                "Unable to resolve the observation identity. "
                "No local action was created or authorized.",
                8000,
            )
            return
        if not self._reviewed_is_ready_to_journal(operation, resolution):
            # The only mutable context required by Reviewed is authentication;
            # explain that race specifically and leave the window usable.
            self._cancel_reviewed_for_authentication_change()
            return
        try:
            result = self._action_manager.queue_desired_state(
                account_login=operation.account_login,
                observation_id=operation.observation_id,
                observation_uuid=resolution.observation_uuid,
                action_type="reviewed",
                desired_state=True,
            )
        except Exception:
            self._clear_reviewed_operation()
            self.statusBar().showMessage(
                "Reviewed could not be saved locally. No local action was created or authorized.",
                8000,
            )
            return

        if result.inserted_action_id is not None:
            action_id = int(result.inserted_action_id)
            self._clear_reviewed_operation()
            self._reviewed_journaled(action_id, result.cancelled_action_ids)
            return
        if result.duplicate_action_id is not None:
            duplicate_id = int(result.duplicate_action_id)
            self._clear_reviewed_operation()
            cancelled_note = describe_cancelled_opposite_actions(
                "Reviewed", tuple(int(a) for a in result.cancelled_action_ids)
            )
            pending_message = f"An equivalent unresolved Reviewed action already exists locally as action #{duplicate_id}."
            status_message = (
                "An equivalent unresolved Reviewed action already exists locally "
                f"as action #{duplicate_id}. No new action was created or authorized."
            )
            if cancelled_note:
                pending_message = f"{pending_message} {cancelled_note}"
                status_message = f"{status_message} {cancelled_note}"
            self._show_pending_actions_access(pending_message)
            self.statusBar().showMessage(status_message, 10000)
            return
        self._clear_reviewed_operation()
        self.statusBar().showMessage(
            "Reviewed could not be saved locally. No local action was created or authorized.",
            8000,
        )

    def _reviewed_is_ready_to_journal(
        self,
        operation: _ReviewedOperation,
        resolution: ObservationUUIDResolution,
    ) -> bool:
        """Check immutable operation correlation and live authentication at commit."""
        snapshot = (
            self._action_manager.current_authentication()
            if self._action_manager
            else None
        )
        return bool(
            self._is_active_reviewed_operation(operation)
            and self._reviewed_resolution_request_id == resolution.request_id
            and resolution.observation_id == operation.observation_id
            and operation.authentication_generation
            == self._identify_authentication_generation
            and snapshot is not None
            and snapshot.authenticated
            and self._same_login(snapshot.login, operation.account_login)
            and operation.observation_id > 0
        )

    def _reviewed_journaled(
        self,
        action_id: int,
        cancelled_action_ids: tuple[int, ...] = (),
    ) -> None:
        """Authorize only this row after its local overlay advances the window."""
        if self._closed or self._action_manager is None:
            return
        cancelled_note = describe_cancelled_opposite_actions(
            "Reviewed", tuple(int(a) for a in cancelled_action_ids)
        )
        if self._action_manager.request_dispatch(int(action_id)):
            message = f"Reviewed saved locally as action #{int(action_id)}; authorized for submission."
            if cancelled_note:
                message = f"{message} {cancelled_note}"
            self.statusBar().showMessage(message, 5000)
            return
        self._show_pending_actions_access(
            f"Reviewed action #{int(action_id)} was saved locally but remains paused."
        )
        message = (
            f"Reviewed action #{int(action_id)} was saved locally but remains paused. "
            "Review Pending Identify Actions if needed."
        )
        if cancelled_note:
            message = f"{message} {cancelled_note}"
        self.statusBar().showMessage(message, 10000)
        self._update_pending_action_status()

    def _cancel_reviewed_for_authentication_change(self) -> None:
        if self._reviewed_operation is None:
            return
        self._clear_reviewed_operation()
        self.statusBar().showMessage(
            "Reviewed was cancelled before journaling because authentication changed. "
            "No local action was created or authorized.",
            10000,
        )

    def _clear_reviewed_operation(self) -> None:
        self._reviewed_operation = None
        self._reviewed_resolution_request_id = None
        self._refresh_action_entry_availability()

    def _is_active_reviewed_operation(self, operation: _ReviewedOperation) -> bool:
        return bool(
            not self._closed
            and self._reviewed_operation == operation
            and self._reviewed_operation_generation == operation.generation
        )

    def _show_pending_actions_access(self, message: str) -> None:
        """Keep the existing pending-action route visible after a local outcome."""
        if self._closed:
            return
        self._pending_actions_label.setText(f"Local action status: {message}")
        self._pending_actions_panel.show()

    @staticmethod
    def _same_login(left: str, right: str) -> bool:
        return str(left or "").strip().casefold() == str(right or "").strip().casefold()

    @staticmethod
    def _positive_numeric_id(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        try:
            numeric_id = int(value)
        except (TypeError, ValueError):
            return None
        return numeric_id if numeric_id > 0 else None

    # -- Action-plan mode ---------------------------------------------------

    def _plan_login(self) -> str:
        if self._action_manager is None:
            return ""
        snapshot = self._action_manager.current_authentication()
        return snapshot.login if snapshot.authenticated else ""

    def _plan_details_fresh(
        self, observation_id: int, max_age: float | None = None
    ) -> bool:
        """True once this window has read the observation's full details.

        The journal posts without re-reading the observation, so a plan row
        is only judged against details this window fetched itself; ``max_age``
        additionally bounds how old those details may be.
        """
        loaded_at = self._detail_loaded_at.get(observation_id)
        state = self._detail_states.get(observation_id)
        if loaded_at is None or state is None or state.status != "complete":
            return False
        return max_age is None or time.monotonic() - loaded_at <= max_age

    def _plan_evaluation(self, observation, action) -> PlanEvaluation:
        plan = self._action_plan
        return evaluate_planned_action(
            action,
            observation,
            self._plan_login(),
            plan.taxa.get(action.taxon_id) if plan is not None else None,
        )

    def _update_plan_banner(self) -> None:
        plan = self._action_plan
        if plan is None or self._closed or not self._session.items:
            return
        observation = self._current_observation()
        action = plan.action_for(observation.obs_id)
        title = (
            f"Action plan “{plan.name}” · {len(self._plan_submitted)} of "
            f"{len(plan.actions)} submitted this session"
        )
        if action is None:
            self._plan_banner.set_content(
                title=title,
                action="",
                kind=KIND_NOT_PLANNED,
                state="This observation is not in the plan; it was added to the queue separately.",
            )
            return
        title = (
            f"Action plan “{plan.name}” · row {plan.position_of(observation.obs_id)} "
            f"of {len(plan.actions)} · {len(self._plan_submitted)} submitted this session"
        )
        taxon = plan.taxa.get(action.taxon_id)
        taxon_name = taxon.name if taxon is not None else action.taxon_name
        if action.action == ACTION_COMMENT:
            action_text = "Comment only"
            if action.tag_others and taxon_name:
                action_text += f" · tags identifiers who disagree with {taxon_name}"
        else:
            action_text = f"Add ID: {taxon_name}"
            if action.tag_others:
                action_text += " · tags identifiers who disagree"
        common = {"title": title, "action": action_text, "note": action.note}
        if not self._plan_login():
            self._plan_banner.set_content(
                **common,
                kind=KIND_WAITING,
                state="Sign in to iNaturalist to work through this plan.",
            )
            return
        if not self._plan_details_fresh(observation.obs_id):
            detail = self._detail_states.get(observation.obs_id)
            status = detail.status if detail is not None else ""
            if status == "failed":
                waiting = (
                    "Couldn't load this observation's current identifications. "
                    "Press P to try again."
                )
            elif status == "missing":
                waiting = (
                    "iNaturalist didn't return this observation; it may have been "
                    "deleted or hidden. Press P to try again."
                )
            else:
                waiting = (
                    "Loading this observation's current identifications and "
                    "comments… P waits for them, then opens the pre-filled dialog."
                )
            self._plan_banner.set_content(
                **common,
                kind=KIND_WAITING,
                state=waiting,
                apply_enabled=self._plan_submitted_action(observation.obs_id, action)
                is None,
            )
            return
        evaluation = self._plan_evaluation(observation, action)
        submitted = self._plan_submitted_action(observation.obs_id, action)
        if evaluation.state == STATE_DONE:
            self._plan_banner.set_content(
                **common,
                kind=KIND_DONE,
                state=f"Nothing to post: {evaluation.reason}",
            )
            return
        if submitted is not None:
            self._plan_banner.set_content(
                **common,
                kind=KIND_SUBMITTED,
                state=(
                    f"Submitted as local action #{submitted}. It shows here as done "
                    "once iNaturalist confirms it; if it stalls, see pending actions."
                ),
                body=evaluation.body,
            )
            return
        if action.action == ACTION_COMMENT:
            state = "Ready. P opens Comment pre-filled; nothing posts until you Submit."
        else:
            state = (
                "Ready. P opens Add ID pre-filled; nothing posts until you Submit. "
                f"Explicit disagreement: {'yes' if evaluation.disagreement else 'no'}."
            )
        self._plan_banner.set_content(
            **common,
            kind=KIND_READY,
            state=state,
            body=evaluation.body,
            warnings=evaluation.warnings,
            apply_enabled=True,
        )

    def _apply_planned_action(self) -> None:
        """Open Add ID or Comment pre-filled from the current plan row.

        Never posts: the user reviews the photos and the pre-filled text and
        presses Submit in the dialog, which journals the action as usual.
        """
        plan = self._action_plan
        if plan is None or self._closed or not self._session.items:
            return
        observation = self._current_observation()
        action = plan.action_for(observation.obs_id)
        if action is None:
            self.statusBar().showMessage("This observation is not in the action plan.", 5000)
            return
        if self._plan_submitted_action(observation.obs_id, action) is not None:
            self.statusBar().showMessage(
                "This plan row was already submitted; see Pending Identify actions.",
                5000,
            )
            return
        if not self._plan_login():
            self.statusBar().showMessage("Sign in to iNaturalist first.", 5000)
            return
        if not self._plan_details_fresh(observation.obs_id, PLAN_DETAIL_MAX_AGE_SECONDS):
            # _details_loaded calls back here for this observation. A read
            # already in flight is newer than anything held, so wait for it
            # rather than discarding it and queueing another.
            self._plan_open_after_refresh = observation.obs_id
            state = self._detail_states.get(observation.obs_id)
            if state is None or state.status != "in_flight":
                self._refresh_current_observation()
            self._update_plan_banner()
            self.statusBar().showMessage(
                "Loading this observation before showing the planned action…", 5000
            )
            return
        evaluation = self._plan_evaluation(observation, action)
        self._update_plan_banner()
        if not evaluation.ready:
            self.statusBar().showMessage(f"Nothing to post: {evaluation.reason}", 6000)
            return
        is_comment = action.action == ACTION_COMMENT
        can_open = self._can_open_comment() if is_comment else self._can_open_add_id()
        if not can_open:
            self.statusBar().showMessage(
                "Finish or cancel the open Identify action first.", 5000
            )
            return
        if is_comment:
            self._plan_prefill = ("comment", (evaluation.body,))
            self._open_comment()
            opened = self._comment_dialog is not None
        else:
            taxon = plan.taxa.get(action.taxon_id) or StudyTaxon(
                action.taxon_id, action.taxon_name
            )
            self._plan_prefill = (
                "identify",
                (taxon, evaluation.body, evaluation.disagreement),
            )
            self._open_add_id()
            opened = self._add_id_dialog is not None
        self._plan_prefill = None
        self._plan_dialog_observation = observation.obs_id if opened else None

    def _plan_submitted_action(self, observation_id: int, action) -> int | None:
        """The local action already carrying this plan row, if any.

        Covers rows submitted in an earlier session whose journal entry is
        still unresolved, so a restart can't offer the same post twice. An
        action that ended without posting, belongs to another account, or
        posts something else doesn't count.
        """
        submitted = self._plan_submitted.get(observation_id)
        if self._action_manager is None:
            return submitted
        login = self._plan_login().casefold()
        unresolved: int | None = None
        for row in self._action_manager.actions_for_observation(observation_id):
            journaled = present_identify_action(row)
            usable = (
                journaled.account_login.strip().casefold() == login
                and journaled.state not in _PLAN_RELEASED_STATES
            )
            if journaled.local_action_id == submitted:
                if usable:
                    return submitted
                submitted = None
            elif (
                usable
                and unresolved is None
                and journaled.state in _REVIEWED_BLOCKING_STATES
                and self._journal_action_is_plan_row(journaled, action)
            ):
                unresolved = journaled.local_action_id
        return submitted if submitted is not None else unresolved

    @staticmethod
    def _journal_action_is_plan_row(
        journaled: IdentifyActionPresentation, action: PlannedAction
    ) -> bool:
        """True when a journal row posts what this plan row would post."""
        if action.action == ACTION_COMMENT:
            # The posted body may add @mentions, or edits, around the text.
            return journaled.action_type == "comment" and contains_planned_comment(
                journaled.payload_body, action.comment
            )
        return (
            journaled.action_type == "identification"
            and journaled.taxon_id == action.taxon_id
        )

    def _posts_plan_row(self, observation_id: int, action: dict) -> bool:
        """True for this account's action on a plan row, whoever submitted it.

        Covers rows submitted in an earlier session or another window, which
        ``_plan_submitted`` doesn't list.
        """
        planned = self._action_plan.action_for(observation_id)
        if planned is None:
            return False
        journaled = present_identify_action(action)
        return (
            journaled.account_login.strip().casefold() == self._plan_login().casefold()
            and self._journal_action_is_plan_row(journaled, planned)
        )

    def _plan_row_unfinished(self, observation: StudyObservation) -> bool:
        """True when a plan row still has something to post here.

        Such rows are shown even when the observation is already reviewed:
        iNaturalist marks it reviewed when you add an ID, which is exactly
        where follow-up comments are planned.
        """
        if self._action_plan is None:
            return False
        action = self._action_plan.action_for(observation.obs_id)
        return (
            action is not None
            and self._plan_evaluation(observation, action).ready
            and self._plan_submitted_action(observation.obs_id, action) is None
        )

    def _current_plan_details_arrived(self) -> None:
        """Re-judge the current plan row, and open it if P was waiting."""
        self._update_plan_banner()
        if self._plan_open_after_refresh == self._current_observation().obs_id:
            self._plan_open_after_refresh = None
            self._apply_planned_action()

    def _reconcile_plan_submission(self, action: object) -> None:
        """Follow a plan row's journal action once it changes state."""
        if self._action_plan is None or not isinstance(action, dict):
            return
        observation_id = _coerce_int(action.get("observation_id"))
        state = str(action.get("state") or "")
        if observation_id is not None and state in _PLAN_RELEASED_STATES:
            recorded = self._plan_submitted.get(observation_id) == _coerce_int(
                action.get("local_action_id")
            )
            if recorded:
                del self._plan_submitted[observation_id]
            if state == "tracking_cancelled" and (
                recorded or self._posts_plan_row(observation_id, action)
            ):
                # It may have reached iNaturalist, so neither the details held
                # nor a read that began earlier can show whether the row is
                # still needed. Read them again.
                self._discard_detail_reads(observation_id)
                self._detail_loaded_at.pop(observation_id, None)
                if (
                    self._session.items
                    and self._current_observation().obs_id == observation_id
                ):
                    self._start_detail_request(
                        [observation_id],
                        explicit=False,
                        operation="Load action plan details",
                    )
        self._update_plan_banner()

    def _record_plan_submission(self, observation_id: int, action_id: int) -> bool:
        """Remember a journaled plan row; return whether it came from the plan."""
        if (
            self._action_plan is None
            or self._plan_dialog_observation != observation_id
        ):
            return False
        self._plan_dialog_observation = None
        self._plan_submitted[observation_id] = action_id
        self._update_plan_banner()
        return True

    def _open_add_id(self) -> None:
        if self._closed or self._action_manager is None or not self._session.items:
            return
        existing = self._add_id_dialog
        if existing is not None:
            # A tracked pointer still owns the action-entry slot even once
            # isVisible() goes false during close/deferred deletion; never
            # create a replacement, wait for the destroyed callback instead.
            if existing.isVisible():
                existing.raise_()
                existing.activateWindow()
            return
        if (
            self._agree_operation is not None
            or self._comment_dialog is not None
            or self._reviewed_operation is not None
            or self._favorite_dialog is not None
            or self._captive_dialog is not None
        ):
            self._refresh_action_entry_availability()
            self.statusBar().showMessage(
                "Finish or cancel Agree, Comment, Reviewed, Favorite, or Captive/Cultivated "
                "before adding an identification.",
                6000,
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_add_id_availability()
            self.statusBar().showMessage(
                "Authenticate to add an identification. No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local action was created.",
                6000,
            )
            return
        dialog = IdentifyAddIDDialog(
            client=self._client,
            action_manager=self._action_manager,
            observation_id=observation.obs_id,
            observation_uuid=observation.uuid,
            opened_login=snapshot.login,
            parent=self,
            local_taxonomy=self._local_taxonomy,
        )
        dialog.identification_journaled.connect(self._add_id_journaled)
        dialog.pending_actions_requested.connect(self.pending_actions_requested.emit)
        dialog.draft_discarded.connect(
            lambda observation_id, taxon, body, disagree, login=snapshot.login: (
                self._store_add_id_draft(
                    observation_id, login, taxon, body, disagree
                )
            )
        )
        dialog.destroyed.connect(
            lambda _object=None, tracked=dialog: self._add_id_dialog_destroyed(tracked)
        )
        self._add_id_dialog = dialog
        self._refresh_action_entry_availability()
        codex_dialog = self._codex_dialog
        if codex_dialog is not None and codex_dialog.isVisible():
            codex_dialog.hide()

            def restore_codex_dialog() -> None:
                if self._codex_dialog is codex_dialog:
                    codex_dialog.show()

            dialog.finished.connect(restore_codex_dialog)
        dialog.show()
        prefill, self._plan_prefill = self._plan_prefill, None
        if prefill is not None and prefill[0] == "identify":
            planned_taxon, planned_body, planned_disagreement = prefill[1]
            dialog.apply_planned_identification(
                planned_taxon, planned_body, planned_disagreement
            )
            return
        draft = self._add_id_draft
        if (
            draft is not None
            and draft[0] == dialog.observation_id
            and draft[1].casefold() == snapshot.login.strip().casefold()
        ):
            dialog.restore_draft(draft[2], draft[3], draft[4])
            self._add_id_draft = None

    def _store_add_id_draft(
        self,
        observation_id: int,
        login: str,
        taxon: str,
        body: str,
        disagree: bool,
    ) -> None:
        self._add_id_draft = (observation_id, login.strip(), taxon, body, disagree)

    def _add_id_dialog_destroyed(self, dialog: IdentifyAddIDDialog) -> None:
        if self._add_id_dialog is dialog:
            self._add_id_dialog = None
            self._plan_dialog_observation = None
            if not self._closed:
                self._refresh_action_entry_availability()

    def _set_optimistic_taxon(
        self, observation_id: int, action_id: int, taxon: object
    ) -> None:
        """Record a locally-suggested taxon so the header updates immediately.

        The entry is skipped when the suggestion already matches the taxon the
        header shows, since that identification changes nothing to display.
        """
        if not isinstance(taxon, StudyTaxon) or taxon.taxon_id <= 0:
            return
        observation = self._observation_by_id(observation_id)
        current = observation.display_taxon if observation is not None else None
        if current is not None and current.taxon_id == taxon.taxon_id:
            return
        self._optimistic_taxa[observation_id] = _OptimisticTaxon(action_id, taxon)
        if self._session.items and self._current_observation().obs_id == observation_id:
            self._update_header()

    def _observation_by_id(self, observation_id: int):
        for item in self._session.items:
            if item.observation_id == observation_id:
                return item.observation
        return None

    def _add_id_journaled(
        self, action_id: int, observation_id: int, suggested_taxon: object = None
    ) -> None:
        """Advance only after durable enqueue, then authorize this exact row."""
        if self._closed or self._action_manager is None:
            return
        self._record_plan_submission(int(observation_id), int(action_id))
        # Reflect the suggested taxon in the header immediately, before any
        # advance.  It is keyed by observation ID, so it stays correct whether
        # or not Add ID advances to the next observation.
        self._set_optimistic_taxon(int(observation_id), int(action_id), suggested_taxon)
        if (
            self._settings.identify_advance_after_identification
            and self._session.items
            and self._current_observation().obs_id == int(observation_id)
        ):
            # move_observation clamps at the last item, so Add ID never wraps.
            self.move_observation(1)
        if self._action_manager.request_dispatch(int(action_id)):
            self.statusBar().showMessage(
                f"Identification saved locally as action #{int(action_id)}; authorized for submission.",
                5000,
            )
            return
        # The durable row remains visible in the per-observation local-action
        # presentation and action center.  Never broaden this to a queue-wide
        # resume merely because one new row was journaled.
        self.statusBar().showMessage(
            f"Identification saved locally as action #{int(action_id)}; it remains paused. "
            "Review Pending Identify Actions if needed.",
            8000,
        )
        self._update_pending_action_status()

    def _open_comment(self) -> None:
        if self._closed or self._action_manager is None or not self._session.items:
            return
        existing = self._comment_dialog
        if existing is not None:
            # A tracked pointer still owns the action-entry slot even once
            # isVisible() goes false during close/deferred deletion; never
            # create a replacement, wait for the destroyed callback instead.
            if existing.isVisible():
                existing.raise_()
                existing.activateWindow()
            return
        if (
            self._agree_operation is not None
            or self._add_id_dialog is not None
            or self._reviewed_operation is not None
            or self._favorite_dialog is not None
            or self._captive_dialog is not None
        ):
            self._refresh_action_entry_availability()
            self.statusBar().showMessage(
                "Finish or cancel Add ID, Agree, Reviewed, Favorite, or Captive/Cultivated "
                "before adding a comment.",
                6000,
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_comment_availability()
            self.statusBar().showMessage(
                "Authenticate to add a comment. No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local action was created.",
                6000,
            )
            return
        dialog = IdentifyCommentDialog(
            action_manager=self._action_manager,
            observation_id=observation.obs_id,
            observation_uuid=observation.uuid,
            opened_login=snapshot.login,
            parent=self,
        )
        dialog.comment_journaled.connect(self._comment_journaled)
        dialog.pending_actions_requested.connect(self.pending_actions_requested.emit)
        dialog.destroyed.connect(
            lambda _object=None, tracked=dialog: self._comment_dialog_destroyed(tracked)
        )
        self._comment_dialog = dialog
        self._refresh_action_entry_availability()
        dialog.show()
        prefill, self._plan_prefill = self._plan_prefill, None
        if prefill is not None and prefill[0] == "comment":
            dialog.apply_planned_comment(prefill[1][0])

    def _comment_dialog_destroyed(self, dialog: IdentifyCommentDialog) -> None:
        if self._comment_dialog is dialog:
            self._comment_dialog = None
            self._plan_dialog_observation = None
            if not self._closed:
                self._refresh_action_entry_availability()

    def _comment_journaled(self, action_id: int, observation_id: int) -> None:
        """Authorize only the exact inserted row.

        A plain comment never navigates; a comment posted from an action-plan
        row advances like Add ID does, so a plan can be worked through in order.
        """
        if self._closed or self._action_manager is None:
            return
        from_plan = self._record_plan_submission(int(observation_id), int(action_id))
        if (
            from_plan
            and self._settings.identify_advance_after_identification
            and self._session.items
            and self._current_observation().obs_id == int(observation_id)
        ):
            self.move_observation(1)
        if self._action_manager.request_dispatch(int(action_id)):
            self.statusBar().showMessage(
                f"Comment saved locally as action #{int(action_id)}; authorized for submission.",
                5000,
            )
            return
        self._show_pending_actions_access(
            f"Comment action #{int(action_id)} was saved locally but remains paused."
        )
        self.statusBar().showMessage(
            f"Comment action #{int(action_id)} was saved locally but remains paused. "
            "Review Pending Identify Actions if needed.",
            8000,
        )
        self._update_pending_action_status()

    def _open_favorite(self) -> None:
        if self._closed or self._action_manager is None or not self._session.items:
            return
        existing = self._favorite_dialog
        if existing is not None:
            # A tracked pointer still owns the action-entry slot even once
            # isVisible() goes false during close/deferred deletion; never
            # create a replacement, wait for the destroyed callback instead.
            if existing.isVisible():
                existing.raise_()
                existing.activateWindow()
            return
        if (
            self._add_id_dialog is not None
            or self._comment_dialog is not None
            or self._agree_operation is not None
            or self._reviewed_operation is not None
            or self._captive_dialog is not None
        ):
            self._refresh_action_entry_availability()
            self.statusBar().showMessage(
                "Finish or cancel Add ID, Agree, Comment, Reviewed, or Captive/Cultivated "
                "before changing Favorite.",
                6000,
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_favorite_availability()
            self.statusBar().showMessage(
                "Authenticate to add or remove this observation from favorites. "
                "No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local action was created.",
                6000,
            )
            return
        dialog = IdentifyFavoriteDialog(
            action_manager=self._action_manager,
            observation_id=observation.obs_id,
            observation_uuid=observation.uuid,
            opened_login=snapshot.login,
            parent=self,
        )
        dialog.favorite_journaled.connect(self._favorite_journaled)
        dialog.pending_actions_requested.connect(self.pending_actions_requested.emit)
        dialog.destroyed.connect(
            lambda _object=None, tracked=dialog: self._favorite_dialog_destroyed(
                tracked
            )
        )
        self._favorite_dialog = dialog
        self._refresh_action_entry_availability()
        dialog.show()

    def _favorite_dialog_destroyed(self, dialog: IdentifyFavoriteDialog) -> None:
        if self._favorite_dialog is dialog:
            self._favorite_dialog = None
            if not self._closed:
                self._refresh_action_entry_availability()

    def _favorite_journaled(
        self,
        action_id: int,
        observation_id: int,
        desired_state: bool,
        cancelled_action_ids: object,
    ) -> None:
        """Never advance; authorize only this exact new local row."""
        del observation_id
        if self._closed or self._action_manager is None:
            return
        cancelled_ids = (
            tuple(int(a) for a in cancelled_action_ids)
            if isinstance(cancelled_action_ids, (tuple, list))
            else ()
        )
        cancelled_note = describe_cancelled_opposite_actions("Favorite", cancelled_ids)
        verb = "addition" if desired_state else "removal"
        if self._action_manager.request_dispatch(int(action_id)):
            message = (
                f"Favorite {verb} saved locally as action #{int(action_id)}; "
                "authorized for submission."
            )
            if cancelled_note:
                message = f"{message} {cancelled_note}"
            self.statusBar().showMessage(message, 5000)
            return
        self._show_pending_actions_access(
            f"Favorite action #{int(action_id)} was saved locally but remains paused."
        )
        message = (
            f"Favorite action #{int(action_id)} remains paused. "
            "Review Pending Identify Actions if needed."
        )
        if cancelled_note:
            message = f"{message} {cancelled_note}"
        self.statusBar().showMessage(message, 10000)
        self._update_pending_action_status()

    def _open_captive(self) -> None:
        if self._closed or self._action_manager is None or not self._session.items:
            return
        existing = self._captive_dialog
        if existing is not None:
            # A tracked pointer still owns the action-entry slot even once
            # isVisible() goes false during close/deferred deletion; never
            # create a replacement, wait for the destroyed callback instead.
            if existing.isVisible():
                existing.raise_()
                existing.activateWindow()
            return
        if (
            self._add_id_dialog is not None
            or self._comment_dialog is not None
            or self._agree_operation is not None
            or self._reviewed_operation is not None
            or self._favorite_dialog is not None
        ):
            self._refresh_action_entry_availability()
            self.statusBar().showMessage(
                "Finish or cancel Add ID, Agree, Comment, Reviewed, or Favorite "
                "before changing your Captive/Cultivated vote.",
                6000,
            )
            return
        snapshot = self._action_manager.current_authentication()
        if not snapshot.authenticated:
            self._update_captive_availability()
            self.statusBar().showMessage(
                "Authenticate to change your Captive/Cultivated vote. No local action was created.",
                6000,
            )
            return
        observation = self._current_observation()
        if self._positive_numeric_id(observation.obs_id) is None:
            self.statusBar().showMessage(
                "This observation has no stable numeric ID. No local action was created.",
                6000,
            )
            return
        dialog = IdentifyCaptiveDialog(
            action_manager=self._action_manager,
            observation_id=observation.obs_id,
            observation_uuid=observation.uuid,
            opened_login=snapshot.login,
            parent=self,
        )
        dialog.quality_metric_journaled.connect(self._captive_journaled)
        dialog.pending_actions_requested.connect(self.pending_actions_requested.emit)
        dialog.destroyed.connect(
            lambda _object=None, tracked=dialog: self._captive_dialog_destroyed(tracked)
        )
        self._captive_dialog = dialog
        self._refresh_action_entry_availability()
        dialog.show()

    def _captive_dialog_destroyed(self, dialog: IdentifyCaptiveDialog) -> None:
        if self._captive_dialog is dialog:
            self._captive_dialog = None
            if not self._closed:
                self._refresh_action_entry_availability()

    def _captive_journaled(
        self,
        action_id: int,
        observation_id: int,
        vote: str,
        cancelled_action_ids: object,
    ) -> None:
        """Never advance; authorize only this exact new local row."""
        del observation_id
        if self._closed or self._action_manager is None:
            return
        cancelled_ids = (
            tuple(int(a) for a in cancelled_action_ids)
            if isinstance(cancelled_action_ids, (tuple, list))
            else ()
        )
        cancelled_note = describe_cancelled_conflicting_actions(
            "Captive/Cultivated", cancelled_ids
        )
        label = {
            "disagree": "Captive/Cultivated vote",
            "agree": "Wild vote",
            "remove": "Wild/Captive vote removal",
        }.get(vote, "Captive/Cultivated vote")
        if self._action_manager.request_dispatch(int(action_id)):
            message = f"{label} saved locally as action #{int(action_id)}; authorized for submission."
            if cancelled_note:
                message = f"{message} {cancelled_note}"
            self.statusBar().showMessage(message, 5000)
            return
        self._show_pending_actions_access(
            f"{label} action #{int(action_id)} was saved locally but remains paused."
        )
        message = (
            f"{label} action #{int(action_id)} remains paused. "
            "Review Pending Identify Actions if needed."
        )
        if cancelled_note:
            message = f"{message} {cancelled_note}"
        self.statusBar().showMessage(message, 10000)
        self._update_pending_action_status()

    def _current_detail_read_token(self) -> str:
        """Get the current in-memory token only when starting a safe read."""
        return str(self._read_auth_provider() or "").strip()

    def _is_current_detail_request(self, request: _DetailRequest) -> bool:
        return (
            not self._closed
            and request.generation == self._generation
            and request.authentication_generation
            == self._detail_authentication_generation
        )

    def _invalidate_detail_authentication_context(self) -> None:
        """Reject old-auth callbacks and make their detail states retryable."""
        self._detail_authentication_generation += 1
        for state in self._detail_states.values():
            if state.status != "in_flight":
                continue
            state.status = "not_requested"
            state.last_attempt = 0.0
            state.last_attempt_at = ""
            state.retry_after = 0.0
            state.automatic_attempts = 0
            state.diagnostic = ""

    def _update_pending_action_status(self, *, render_info: bool = True) -> None:
        if self._closed or self._action_manager is None or not self._session.items:
            self._pending_actions_panel.hide()
            return
        observation_id = self._current_observation().obs_id
        actions = [
            present_identify_action(action)
            for action in self._action_manager.actions_for_observation(observation_id)
        ]
        self._info_tab.set_pending_actions(
            [
                action
                for action in actions
                if action.is_active or action.requires_attention
            ],
            render=render_info,
        )
        text = compact_observation_action_text(actions)
        if text:
            self._pending_actions_label.setText(f"Local action status: {text}")
            self._pending_actions_panel.show()
        else:
            self._pending_actions_panel.hide()

    def _current_observation(self):
        return self._session.items[self._observation_index].observation

    def _current_photo(self):
        observation = self._current_observation()
        if not observation.photos or self._selected_photo_id is None:
            return None
        self._photo_index = _clamp_photo_index(self._photo_index, observation.photos)
        photo = observation.photos[self._photo_index]
        if photo.photo_id == self._selected_photo_id:
            return photo
        for index, candidate in enumerate(observation.photos):
            if candidate.photo_id == self._selected_photo_id:
                self._photo_index = index
                return candidate
        self._selected_photo_id = photo.photo_id
        return photo

    def closeEvent(self, event) -> None:
        self._closed = True
        self._generation += 1
        self._codex_cancelled.cancel()
        self._discard_codex_dialog()
        self._update_vision_action_availability()
        self._agree_operation = None
        self._agree_resolution_request_id = None
        self._reviewed_operation = None
        self._reviewed_resolution_request_id = None
        if self._add_id_dialog is not None:
            self._add_id_dialog.close()
            self._add_id_dialog = None
        if self._comment_dialog is not None:
            self._comment_dialog.close()
            self._comment_dialog = None
        if self._favorite_dialog is not None:
            self._favorite_dialog.close()
            self._favorite_dialog = None
        if self._captive_dialog is not None:
            self._captive_dialog.close()
            self._captive_dialog = None
        self._remove_shortcut_filter()
        self._prefetch.clear()
        self._settings.identify_window_geometry = self.saveGeometry()
        self._settings.identify_window_state = self.saveState()
        self._settings.identify_splitter_state = self._splitter.saveState()
        self._settings.identify_active_tab = self._tabs.currentIndex()
        self._settings.sync()
        if self._action_manager is not None:
            try:
                self._action_manager.action_changed.disconnect(
                    self._action_manager_changed
                )
                self._action_manager.authentication_context_changed.disconnect(
                    self._action_manager_authentication_changed
                )
                self._action_manager.observation_uuid_resolved.disconnect(
                    self._agree_uuid_resolved
                )
                self._action_manager.observation_uuid_resolved.disconnect(
                    self._reviewed_uuid_resolved
                )
            except (RuntimeError, TypeError):
                pass
        super().closeEvent(event)

    def _remove_shortcut_filter(self) -> None:
        application = QApplication.instance()
        if application is not None:
            application.removeEventFilter(self._shortcut_filter)


def _clamp_photo_index(photo_index: int, photos: list) -> int:
    if not photos:
        return 0
    return max(0, min(photo_index, len(photos) - 1))


def _coerce_int(value: object) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _extract_current_user_id(raw: object) -> int | None:
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("results"), list):
        results = raw["results"]
        raw_user = results[0] if results else {}
    else:
        raw_user = raw.get("user") if isinstance(raw.get("user"), dict) else raw
    if not isinstance(raw_user, dict):
        return None
    try:
        value = raw_user.get("id")
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


_QUALITY_GRADE_LABELS = {
    "research": "Research Grade",
    "needs_id": "Needs ID",
    "casual": "Casual",
}


def _quality_grade_html(quality_grade: str) -> str:
    grade = (quality_grade or "").strip().casefold()
    label = _QUALITY_GRADE_LABELS.get(grade, "Unknown Grade")
    if grade == "research":
        return f"<span style='color:#66aa66'>{label}</span>"
    return label


def _format_image_failure(failure: ImageFailure) -> str:
    if not failure.attempts:
        return "No waterfall candidate diagnostics were available."
    chunks = []
    for attempt in failure.attempts:
        chunks.append(
            "\n".join(
                (
                    f"Candidate: {attempt.candidate_number}",
                    f"Size: {attempt.size}",
                    f"URL: {attempt.url}",
                    f"HTTP status: {attempt.status_code if attempt.status_code is not None else 'Unavailable'}",
                    f"Exception: {attempt.exception_type}",
                    f"Message: {attempt.message}",
                    f"Timestamp: {attempt.timestamp}",
                )
            )
        )
    return "\n\n".join(chunks)


def _format_image_diagnostics(diagnostics: ImageLoadDiagnostics | None) -> str:
    if diagnostics is None:
        return "No image failure details available."
    sections: list[str] = []
    if diagnostics.loaded_size:
        sections.append(f"Loaded size: {diagnostics.loaded_size.title()}")
    if diagnostics.partial_failures:
        sections.append(
            "Higher-quality attempts that failed:\n"
            + _format_image_failure(
                ImageFailure(diagnostics.photo_id, diagnostics.partial_failures)
            )
        )
        sections.append(
            "Automatic original-upgrade retry is delayed until the configured cooldown."
        )
    if diagnostics.complete_failure is not None:
        sections.append(_format_image_failure(diagnostics.complete_failure))
    return "\n\n".join(sections) or "No image failure details available."


def _has_saved_value(value: object) -> bool:
    if value is None:
        return False
    is_empty = getattr(value, "isEmpty", None)
    return not bool(is_empty()) if callable(is_empty) else bool(value)
