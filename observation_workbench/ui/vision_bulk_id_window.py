"""Review a fixed, confidence-ranked batch of MycoMap Vision predictions."""

from collections import deque
from functools import partial
from math import ceil
from threading import Event
from time import monotonic

from PySide6.QtCore import QObject, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.api.mycomap_vision import MycomapVisionClient
from observation_workbench.services import vision_bulk_id as vision
from observation_workbench.services.identification_guard import (
    SKIP_DNA_BARCODE,
    SKIP_REASON_TEXT,
    SKIP_RELATIONSHIP_CHANGED,
    evaluate_identification_guard,
    guard_skip_reason,
    identification_disagreement_for,
    user_current_identifications,
)
from observation_workbench.services.local_taxonomy import shared_local_taxonomy
from observation_workbench.services.local_vision import shared_local_vision
from observation_workbench.services.visual_bulk_id import observation_has_dna_barcode
from observation_workbench.ui.identify_window import (
    _MYCOMAP_VISION_POOL,
    _MycomapVisionWorker,
)
from observation_workbench.ui.visual_bulk_id_window import _PageWorker
from observation_workbench.ui.visual_bulk_thumbnails import (
    ThumbnailLoader,
    bucket_for_pixels,
)


class _VisionPacing:
    """Shared by all grids and prefetched batches on the GUI thread."""

    def __init__(self, per_minute=14, gap=1.0):
        self.per_minute = per_minute
        self.gap = gap
        self.starts = deque()
        self.cooldown = 0.0

    def delay(self) -> float:
        now = monotonic()
        while self.starts and self.starts[0] <= now - 61:
            self.starts.popleft()
        # Leave headroom for interactive requests in the Identify viewer.
        until = self.cooldown
        if len(self.starts) >= self.per_minute:
            until = max(until, self.starts[0] + 61)
        if self.starts:
            until = max(until, self.starts[-1] + self.gap)
        return max(0.0, until - now)

    def defer(self, seconds):
        self.cooldown = max(self.cooldown, monotonic() + seconds)


_pacing = _VisionPacing()
# The local copy has no limit of its own, but reads each observation twice from iNaturalist,
# which asks for no more than about 60 requests a minute.
_local_pacing = _VisionPacing(per_minute=28, gap=2.0)


def _unseen_page(fetch, db, login, cursor, cancelled):
    """Bypass fully reviewed pages before spending any Vision requests."""
    while not cancelled.is_set():
        page = fetch(cursor=cursor)
        reviewed = db.vision_reviewed_ids(
            login, (obs.obs_id for obs in page.observations)
        )
        page.excluded += len(reviewed)
        page.observations = [
            obs for obs in page.observations if obs.obs_id not in reviewed
        ]
        if page.observations or page.exhausted or cursor == page.next_cursor:
            return cursor, page
        cursor = page.next_cursor
    return None


class _Batch(QObject):
    """Only two outstanding calls, so abandoning a batch stops further spending."""

    changed = Signal()

    def __init__(self, window, cursor, previous=None):
        super().__init__(window)
        self.cancelled = Event()
        self.failed_ids = set()
        self.retries = {}
        self.pause_seconds = 0
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._pump)
        self.cursor = cursor
        self.previous = previous is not None
        self.page = None
        self.error = ""
        self.waiting = deque()  # for vision.mycomap.org
        self.local = shared_local_vision(window.settings.local_vision_folder)
        self.local_waiting = deque()  # for the local copy, then for vision.mycomap.org
        self.local_running = set()
        self.running = {}
        self.verdicts = {}
        self.usage = ""
        self.token = window.settings.mycomap_vision_token
        self.invalidated = window.settings.vision_token_invalidated
        self.quota = window.quota_by_token.setdefault(self.invalidated, Event())
        if previous is not None:
            self.page, self.verdicts, self.failed_ids, self.fetch_started = previous
            return
        self.fetch_started = monotonic()
        config = window.config
        options = {
            "order": config.order,
            "per_page": window.batch_size,
            "api_token": window.read_token(),
            "login": window.login,
        }
        if config.history:
            job = partial(vision.fetch_history_batch, window.client, **options)
        else:
            job = partial(
                vision.fetch_batch,
                window.client,
                config.params,
                exclude_identified=config.exclude_identified,
                **options,
            )
        worker = _PageWorker(
            0,
            "page",
            partial(_unseen_page, job, window.db, window.login, cursor, self.cancelled),
        )
        self.signals = worker.signals
        self.signals.finished.connect(self._loaded)
        self.signals.failed.connect(self._failed)
        QThreadPool.globalInstance().start(worker)

    @property
    def ready(self):
        return self.page is not None and not (
            self.waiting or self.local_waiting or self.running
        )

    @Slot(int, str, str)
    def _failed(self, generation, kind, message):
        self.error = message
        self.changed.emit()

    @Slot(int, str, object)
    def _loaded(self, generation, kind, payload):
        if self.cancelled.is_set() or payload is None:
            return
        self.cursor, page = payload
        self.page = page
        for obs in page.observations:
            result = vision.cached_result(obs.obs_id)
            if result is not None:
                self.verdicts[obs.obs_id] = vision.verdict_from_result(result)
            elif not obs.photos:
                self.verdicts[obs.obs_id] = vision.VisionVerdict(blocked="No photos")
            elif self.local is not None and not observation_has_dna_barcode(obs):
                self.local_waiting.append(obs.obs_id)
            else:
                self.waiting.append(obs.obs_id)
        self._pump()

    def _pump(self):
        if self.cancelled.is_set():
            return
        self.timer.stop()
        self.pause_seconds = 0
        while (self.local_waiting or self.waiting) and len(self.running) < 2:
            delays = []
            if self.local_waiting:
                delays.append(_local_pacing.delay())
                if not delays[-1]:
                    _local_pacing.starts.append(monotonic())
                    self._ask_local(self.local_waiting.popleft())
                    continue
            if self.waiting:
                if self.quota.is_set() or self.invalidated.is_set() or not self.token:
                    message = (
                        "Vision allowance exhausted"
                        if self.quota.is_set()
                        else "Vision token changed or missing · Reload"
                    )
                    self._give_up_waiting(vision.VisionVerdict(blocked=message))
                    continue
                delays.append(_pacing.delay())
                if not delays[-1]:
                    _pacing.starts.append(monotonic())
                    self._ask_live(self.waiting.popleft())
                    continue
            delay = min(delays)
            self.pause_seconds = ceil(delay) if delay > 1 and not self.local_waiting else 0
            self.timer.start(max(1, min(1000, ceil(delay * 1000))))
            break
        self.changed.emit()

    def _ask_local(self, oid):
        self.local_running.add(oid)
        self._ask(oid, self.local.identify_inat, (self.cancelled,))

    def _ask_live(self, oid):
        self._ask(
            oid,
            partial(MycomapVisionClient().identify_inat, token=self.token),
            (self.cancelled, self.invalidated, self.quota),
        )

    def _ask(self, oid, lookup, stop_events):
        worker = _MycomapVisionWorker(oid, lookup, stop_events=stop_events)
        self.running[oid] = worker.signals
        worker.signals.loaded.connect(self._answer)
        worker.signals.failed.connect(self._error)
        _MYCOMAP_VISION_POOL.start(worker)

    def _give_up_waiting(self, verdict):
        """No more answers from vision.mycomap.org; the local copy can still go on."""
        self.failed_ids.update(self.waiting)
        while self.waiting:
            self.verdicts[self.waiting.popleft()] = verdict

    @Slot(int, object)
    def _answer(self, oid, result):
        self.running.pop(oid)
        self.local_running.discard(oid)
        vision.remember_result(oid, result)
        self.usage = vision.usage_text(result) or self.usage
        self.verdicts[oid] = vision.verdict_from_result(result)
        self._pump()

    @Slot(int, object)
    def _error(self, oid, error):
        self.running.pop(oid)
        if oid in self.local_running:
            self.local_running.discard(oid)
            self.waiting.append(oid)
            self._pump()
            return
        status = getattr(error, "status_code", None)
        if getattr(error, "code", "") == "quota_exceeded":
            self.quota.set()
        if status == 429 and not self.quota.is_set() and not self.invalidated.is_set():
            delay = getattr(error, "retry_after_seconds", None) or 61
            _pacing.defer(delay if delay > 0 else 61)
            attempts = self.retries.get(oid, 0)
            if attempts < 3:
                self.retries[oid] = attempts + 1
                self.waiting.appendleft(oid)
                self._pump()
                return
        self.failed_ids.add(oid)
        verdict = vision.VisionVerdict(blocked=str(error))
        self.verdicts[oid] = verdict
        if status in (401, 402, 403, 429):
            self._give_up_waiting(verdict)
        self._pump()


class _Card(QFrame):
    def __init__(self, window, obs, verdict):
        super().__init__()
        self.obs = obs
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(3)
        self.photo = QPushButton("Loading…" if obs.photos else "Open observation")
        self.photo.setToolTip(f"Open #{obs.obs_id} in Identify • {obs.observer_login}")
        self.photo.clicked.connect(lambda: window.open_viewer(obs))
        layout.addWidget(self.photo)
        mine = [
            i.taxon for i in user_current_identifications(obs, window.login) if i.taxon
        ]
        title = vision.observation_current_name(obs)
        if mine:
            title += "  ·  You: " + ", ".join(taxon.name for taxon in mine)
        label = QLabel(title)
        label.setToolTip(title)
        layout.addWidget(label)
        self.buttons = []
        if not verdict.blocked:
            for suggestion in (verdict.primary, *verdict.alternatives):
                if suggestion is None:
                    continue
                button = QPushButton(f"{suggestion.percent}   {suggestion.name}")
                button.setToolTip(
                    f"Post {suggestion.name} ({suggestion.rank}) without a comment"
                )
                if suggestion is verdict.primary:
                    button.setStyleSheet(
                        "QPushButton:enabled { background: #20695e; color: white; font-weight: bold; }"
                    )
                button.clicked.connect(
                    lambda checked=False, item=suggestion: window.choose(obs, item)
                )
                duplicate = any(
                    suggestion.matches(taxon, window.taxonomy.matches_scientific_name)
                    for taxon in mine
                )
                button.setEnabled(not duplicate)
                self.buttons.append((button, duplicate))
                layout.addWidget(button)
        layout.addStretch()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        location = vision.short_location(obs.place_guess)
        self.location = QLabel()
        self.location.setTextFormat(Qt.TextFormat.PlainText)
        self.location.setToolTip(location)
        font = self.location.font()
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * 0.92)
        self.location.setFont(font)
        layout.addWidget(self.location)
        self.default = verdict.blocked or (
            "No suggestions"
            if not self.buttons
            else (
                "Already your ID"
                if self.buttons[0][1]
                else f"#{obs.obs_id}  ·  {obs.observed_on}"
            )
        )
        self.update_status(*window.states.get(obs.obs_id, ("", False)))

    def update_status(self, text, locked):
        self.status.setText(text or self.default)
        self.status.setToolTip(text or self.default)
        for button, duplicate in self.buttons:
            button.setEnabled(not locked and not duplicate)


class VisionBulkWindow(QMainWindow):
    def __init__(
        self,
        config,
        login,
        settings,
        client,
        cache,
        db,
        manager,
        read_token,
        open_viewer,
        pending,
    ):
        super().__init__()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle(f"MycoMap Vision Bulk Identify — {config.source_label}")
        self.config, self.login, self.settings = config, login, settings
        self.client, self.manager, self.read_token = client, manager, read_token
        self.db = db
        self.taxonomy = shared_local_taxonomy(settings.cache_dir)
        self.taxonomy.ensure_started()
        self.open_viewer = open_viewer
        self.session_key = vision.progress_key(
            login, config.source_key, config.order, config.exclude_identified
        )
        self.thumbs = ThumbnailLoader(client, cache, parent=self)
        self.thumbs.ready.connect(self._photo)
        self.cards = {}
        self.states = {}
        self.actions = {}
        self.lookups = {}
        self.shutting_down = False
        self.closed = False
        self.quota_by_token = {}
        self.revisit = set()
        self.retry_positions = {}
        self.position = (config.start_cursor, config.start_batch_number)
        self.dna_warning = set()
        self.invalidated_at = {}
        self.history = deque(maxlen=10)
        self.number = config.start_batch_number
        self.current = None
        self.ahead = deque()
        self.rendered = False
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        bar = QHBoxLayout()
        layout.addLayout(bar)
        self.back = QPushButton("Previous")
        self.forward = QPushButton("Next batch")
        self.skip = QPushButton("Skip batch")
        self.skip.clicked.connect(self._skip)
        self.reload = QPushButton("Reload")
        self.back.clicked.connect(self._previous)
        self.forward.clicked.connect(self._next)
        self.reload.clicked.connect(self._reload)
        for button in (self.back, self.forward, self.skip, self.reload):
            bar.addWidget(button)
            button.setEnabled(False)
        self.progress = QLabel()
        self.progress.setMinimumWidth(60)
        bar.addWidget(self.progress, 1)
        bar.addWidget(QLabel("Prefetch"))
        self.prefetch = QSpinBox()
        self.prefetch.setRange(0, vision.MAX_PREFETCH)
        self.prefetch.setSpecialValueText("Off")
        self.prefetch.setValue(config.prefetch_count)
        self.prefetch.setToolTip(
            "Batches to analyze ahead using your Vision allowance. In-flight requests may finish after reducing this."
        )
        self.prefetch.valueChanged.connect(self._prefetch_changed)
        bar.addWidget(self.prefetch)
        bar.addWidget(QLabel("Card width"))
        self.size_box = QSpinBox()
        self.size_box.setRange(vision.MIN_CARD_SIZE, vision.MAX_CARD_SIZE)
        self.size_box.setSingleStep(20)
        self.size_box.setValue(
            vision.clamp_card_size(settings.vision_bulk_state.get("card_size"))
        )
        self.size_box.valueChanged.connect(self._resize_cards)
        bar.addWidget(self.size_box)
        actions = QPushButton("Pending actions")
        actions.clicked.connect(pending)
        bar.addWidget(actions)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        layout.addWidget(self.scroll)
        manager.action_changed.connect(self._action)
        manager.action_confirmed.connect(self._confirmed)
        manager.authentication_context_changed.connect(self._check_account)
        QTimer.singleShot(0, self._start)

    def _check_account(self, *args):
        auth = self.manager.current_authentication()
        if not auth.authenticated or auth.login.casefold() != self.login.casefold():
            self.close_for_shutdown()
            return False
        return True

    def _start(self):
        if self._check_account():
            rows = max(1, self.scroll.viewport().height() // self._height())
            # Qt may still report the small pre-maximize viewport here.
            # Allow scrolling on compact displays, especially when many
            # predictions will match the user's existing IDs and be hidden.
            capacity = self._columns() * rows
            self.batch_size = self.config.batch_size or max(20, min(30, capacity))
            self._show_batch(self.config.start_cursor)

    def _previous(self):
        self.number, cursor, previous = self.history.pop()
        self._show_batch(cursor, _Batch(self, cursor, previous))

    def _skip(self):
        self._advance(True)

    def _next(self):
        self._advance(False)

    def _save_position(self, cursor, number):
        self.position = (cursor, number)
        earliest = min(
            self.retry_positions.values(),
            key=lambda item: item[1],
            default=self.position,
        )
        self.settings.set_vision_bulk_progress(self.session_key, *earliest)

    def _advance(self, skip):
        batch = self.current
        ids = {obs.obs_id for obs in batch.page.observations}
        if not skip:
            # An unconfirmed action may still need a fresh decision, even
            # after this window closes. Only confirmation records it as done.
            retry = ids & (batch.failed_ids | self.revisit)
            for oid in retry:
                self.retry_positions.setdefault(oid, (batch.cursor, self.number))
            ids -= retry
        self.db.mark_vision_reviewed(self.login, ids)
        for oid in ids:
            self.retry_positions.pop(oid, None)
        if batch.ready:
            self.history.append(
                (
                    self.number,
                    batch.cursor,
                    (batch.page, batch.verdicts, batch.failed_ids, batch.fetch_started),
                )
            )
        cursor = batch.page.next_cursor
        if batch.page.exhausted:
            if self.config.history and self.config.order == vision.ORDER_OLDEST:
                self._save_position(cursor, self.number + bool(batch.page.observations))
            else:
                self._save_position(0, 1)
            self.close()
            return
        self.number += 1
        self._save_position(cursor, self.number)
        if self.ahead:
            self._show_batch(batch.page.next_cursor, self.ahead.popleft(), advance=True)
        else:
            self._show_batch(batch.page.next_cursor)

    def _reload(self):
        # A stale relationship can only be retried from new observation data.
        self.thumbs.retry_failed()
        self._show_batch(self.current.cursor)

    def _retire(self, batch):
        batch.cancelled.set()
        batch.changed.disconnect(self._refresh)
        batch.deleteLater()

    def _prefetch_changed(self, count):
        self.settings.update_vision_bulk_state(prefetch_count=count)
        while len(self.ahead) > count:
            self._retire(self.ahead.pop())
        if self.current:
            self._refresh()

    def _fill_ahead(self):
        # Advance one page at a time so later batches never compete with the
        # next batch for a Vision worker. Stop on quota or network errors.
        tail = self.ahead[-1] if self.ahead else self.current
        if (
            len(self.ahead) < self.prefetch.value()
            and tail.ready
            and not tail.page.exhausted
            and not tail.failed_ids
        ):
            batch = _Batch(self, tail.page.next_cursor)
            batch.changed.connect(self._refresh)
            self.ahead.append(batch)

    def _show_batch(self, cursor, batch=None, *, advance=False):
        if self.current:
            self._retire(self.current)
        if not advance:
            while self.ahead:
                self._retire(self.ahead.pop())
        self.cards.clear()
        self.rendered = False
        panel = QWidget()
        self.grid = QGridLayout(panel)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(6)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.scroll.setWidget(panel)
        self.scroll.verticalScrollBar().setValue(0)
        self.current = batch or _Batch(self, cursor)
        if not advance:
            self.current.changed.connect(self._refresh)
        self._refresh()

    def _refresh(self):
        if self.closed:
            return
        batch = self.current
        self.back.setEnabled(bool(self.history) and not self.lookups)
        self.reload.setEnabled((bool(batch.error) or batch.ready) and not self.lookups)
        self.skip.setEnabled(
            bool(batch.page and batch.page.observations) and not self.lookups
        )
        self.forward.setEnabled(batch.ready and not self.lookups)
        last = bool(batch.page and batch.page.exhausted)
        self.forward.setText("Finish" if last else "Next batch")
        destination = "close this window" if last else "go to the next batch"
        self.forward.setToolTip(
            f"After Vision finishes, save your place and {destination}.\n"
            "Failed lookups and unconfirmed IDs remain available on resume.\n"
            "No additional IDs are posted."
        )
        self.skip.setToolTip(
            f"Save your place and {destination} without waiting for Vision.\n"
            "Mark everything as reviewed, including failed and unfinished lookups.\n"
            "No additional IDs are posted."
        )
        self.progress.setToolTip("")
        prefix = f"Batch {self.number}  ·  "
        if batch.error:
            self.progress.setText(prefix + "Load failed: " + batch.error)
            return
        if not batch.page:
            self.progress.setText(
                prefix + f"Loading up to {self.batch_size} observations…"
            )
            return
        observations = batch.page.observations
        self.progress.setText(
            prefix + f"{len(batch.verdicts)}/{len(observations)} reviewed by Vision"
        )
        if not batch.ready:
            if batch.pause_seconds:
                self.progress.setText(
                    self.progress.text()
                    + f"  ·  Vision resumes in {batch.pause_seconds}s"
                )
            if batch.page.excluded:
                self.progress.setText(
                    self.progress.text() + f"  ·  {batch.page.excluded} skipped"
                )
            for obs in observations:
                if obs.photos:
                    self.thumbs.request(obs.photos[0], self._bucket())
            return
        if not self.rendered:
            self.rendered = True
            if not batch.previous:
                self._save_position(batch.cursor, self.number)
                # An earlier batch may have covered this observation while
                # another identification of it was already prefetched.
                seen = self.db.vision_reviewed_ids(
                    self.login, (obs.obs_id for obs in observations)
                )
                batch.page.excluded += len(seen)
                observations[:] = [
                    obs for obs in observations if obs.obs_id not in seen
                ]
            matches = {
                obs.obs_id
                for obs in observations
                if not self._stale(obs.obs_id)
                and self._sort_key(obs)[0] == vision.TIER_ALREADY
            }
            self.db.mark_vision_reviewed(self.login, matches)
            for obs in sorted(observations, key=self._sort_key):
                if obs.obs_id in matches:
                    continue
                card = _Card(self, obs, batch.verdicts[obs.obs_id])
                if self._stale(obs.obs_id):
                    card.update_status("Taxon changed · Reload before retrying", True)
                self.cards[obs.obs_id] = card
            self._arrange()
        self._fill_ahead()
        suffix = (
            f"{len(self.cards)} of {len(observations)} shown · {len(observations) - len(self.cards)} matches hidden"
            if observations
            else "No matching observations in this batch"
        )
        if batch.page.excluded:
            suffix += (
                f"  ·  {batch.page.excluded} previously saved"
                if self.config.history
                else f"  ·  {batch.page.excluded} skipped"
            )
        if isinstance(batch.page, vision.HistoryPage):
            if batch.page.duplicate_ids:
                suffix += f"  ·  {batch.page.duplicate_ids} repeat IDs"
            if batch.page.unavailable:
                suffix += f"  ·  {batch.page.unavailable} unavailable"
        if batch.page.exhausted:
            suffix += "  ·  Last batch"
        if self.ahead:
            ready = sum(item.ready for item in self.ahead)
            suffix += f"  ·  {ready}/{len(self.ahead)} ahead ready"
            if self.ahead[-1].pause_seconds:
                suffix += f"  ·  Prefetch resumes in {self.ahead[-1].pause_seconds}s"
            elif self.ahead[-1].error or self.ahead[-1].failed_ids:
                suffix += "  ·  Prefetch paused"
        self.progress.setText(prefix + suffix)
        self.progress.setToolTip(
            prefix
            + suffix
            + "\nHidden matches are remembered automatically. Skipped observations can include earlier hidden matches."
        )
        if self.lookups:
            self.statusBar().showMessage(
                f"Checking {len(self.lookups)} selected name(s) before posting…"
            )
            return
        self.statusBar().showMessage(
            "Click a photo to inspect it. Click a name to post without a comment.    "
            + batch.usage
        )

    def _stale(self, oid):
        # History snapshots and prefetched pages keep their original fetch time.
        return self.current.fetch_started <= self.invalidated_at.get(oid, -1)

    def _sort_key(self, obs):
        verdict = self.current.verdicts[obs.obs_id]
        tier = vision.TIER_ACTIONABLE
        if any(
            i.taxon
            and verdict.matches_current_id(
                i.taxon, self.taxonomy.matches_scientific_name
            )
            for i in user_current_identifications(obs, self.login)
        ):
            tier = vision.TIER_ALREADY
        elif verdict.blocked or not verdict.primary:
            tier = vision.TIER_NO_SUGGESTION
        return vision.card_sort_key(tier, verdict.confidence, 0)

    def _columns(self):
        return max(
            1, (self.scroll.viewport().width() + 6) // (self.size_box.value() + 6)
        )

    def _height(self):
        return int(self.size_box.value() * 0.64) + 7 * self.fontMetrics().height() + 80

    def _bucket(self):
        return bucket_for_pixels(int(self.size_box.value() * self.devicePixelRatioF()))

    def _resize_cards(self, value):
        self.settings.update_vision_bulk_state(card_size=value)
        self._arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.cards:
            self._arrange()

    def _arrange(self):
        columns = self._columns()
        width = self.size_box.value()
        for index, card in enumerate(self.cards.values()):
            card.setFixedSize(width, self._height() - 6)
            card.location.setText(
                card.location.fontMetrics().elidedText(
                    card.location.toolTip(), Qt.TextElideMode.ElideRight, width - 18
                )
            )
            card.photo.setFixedSize(width - 14, int(width * 0.64))
            card.photo.setIconSize(card.photo.size())
            self.grid.addWidget(card, *divmod(index, columns))
            if card.obs.photos:
                photo = card.obs.photos[0]
                self.thumbs.request(photo, self._bucket())
                self._set_photo(card, photo.photo_id)

    def _photo(self, pid):
        for card in self.cards.values():
            if card.obs.photos and card.obs.photos[0].photo_id == pid:
                self._set_photo(card, pid)

    def _set_photo(self, card, pid):
        pixmap = self.thumbs.pixmap(pid, self._bucket())
        if pixmap:
            card.photo.setText("")
            card.photo.setIcon(QIcon(pixmap))
        elif self.thumbs.failed(pid, self._bucket()):
            card.photo.setText("Photo unavailable · Open")

    def _state(self, oid, text, locked=False):
        self.states[oid] = text, locked
        if oid in self.cards:
            self.cards[oid].update_status(text, locked)

    def choose(self, obs, suggestion):
        oid = obs.obs_id
        if (
            self.closed
            or self._stale(oid)
            or self.states.get(oid, ("", False))[1]
            or not self._check_account()
        ):
            return
        self.revisit.add(oid)
        self._state(oid, "Checking " + suggestion.name + "…", True)
        local_ids = tuple(
            match.taxon_id
            for match in self.taxonomy.search(suggestion.name, limit=10)
            if match.scientific_name.casefold() == suggestion.name.casefold()
        )
        worker = _PageWorker(
            oid,
            "taxon",
            partial(
                vision.resolve_name_online,
                self.client,
                suggestion.name,
                local_ids,
            ),
        )
        self.lookups[oid] = (worker.signals, obs, suggestion)
        self._refresh()
        worker.signals.finished.connect(self._resolved)
        worker.signals.failed.connect(self._lookup_failed)
        QThreadPool.globalInstance().start(worker)

    def _lookup_failed(self, oid, kind, message):
        self.lookups.pop(oid)
        self._refresh()
        self._state(oid, "Taxon lookup failed: " + message)

    def _resolved(self, oid, kind, matches):
        try:
            if not matches:
                self._state(oid, "No exact active fungal name on iNaturalist")
            elif len(matches) > 1:
                self._state(oid, "Multiple exact matches · Open photo to review")
            else:
                self._queue_resolved(oid, matches[0])
        finally:
            self.lookups.pop(oid, None)
            self._refresh()

    def _queue_resolved(self, oid, taxon):
        _, obs, suggestion = self.lookups[oid]
        if not obs.uuid:
            self._state(oid, "Missing observation UUID")
            return
        disagreement = identification_disagreement_for(obs, taxon.taxon_id)
        dna = self.config.skip_dna_barcode and (
            observation_has_dna_barcode(obs) or oid in self.dna_warning
        )
        warnings = []
        if suggestion.rank and suggestion.rank.casefold() != taxon.rank.casefold():
            warnings.append(
                f"Vision lists {suggestion.name} at the {suggestion.rank} rank. "
                f"iNaturalist lists it at the {taxon.rank} rank."
            )
        if dna:
            warnings.append("This observation has a DNA Barcode ITS field.")
        if disagreement:
            warnings.append(
                "This broader ID will explicitly disagree with the finer identification."
            )
        if (
            warnings
            and QMessageBox.question(
                self,
                "Confirm identification",
                "\n".join(warnings) + f"\nPost {taxon.name} ({taxon.rank}) on #{oid}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            self._state(oid, "")
            return
        if self.closed or not self._check_account():
            return
        guard = self.config.guard(dna_confirmed=dna)
        decision = evaluate_identification_guard(
            obs,
            guard,
            login=self.login,
            target_taxon_id=taxon.taxon_id,
            disagreement=disagreement,
        )
        if not decision.proceed:
            self._state(oid, decision.text)
            return
        try:
            result = self.manager.queue_identification(
                account_login=self.login,
                observation_id=oid,
                observation_uuid=obs.uuid,
                taxon_id=taxon.taxon_id,
                body="",
                disagreement=disagreement,
                guard=guard,
                vision_review=True,
            )
        except ValueError as exc:
            self._state(oid, str(exc))
            return
        self.actions[result.action_id] = (oid, taxon.name)
        self._state(oid, "Queued · " + taxon.name, True)
        if result.duplicate_action_id is not None:
            self._state(oid, "Already pending · See pending actions", True)
            return
        _, rejections = self.manager.request_dispatch_actions_with_results(
            (result.action_id,)
        )
        if rejections:
            self._state(oid, rejections[0].reason, True)

    def _confirmed(self, oid, _uuid):
        # Pending actions can confirm a linked retry with a different action ID.
        if self.closed or oid not in self.revisit:
            return
        if oid not in self.db.vision_reviewed_ids(self.login, [oid]):
            return
        self.revisit.discard(oid)
        if self.retry_positions.pop(oid, None) is not None:
            self._save_position(*self.position)
        self._state(oid, "Confirmed", True)

    def _action(self, action):
        entry = self.actions.get(action.get("local_action_id"))
        if not entry:
            return
        oid, name = entry
        state = action["state"]
        reason = guard_skip_reason(action.get("last_error_json"))
        if reason == SKIP_RELATIONSHIP_CHANGED:
            self.invalidated_at[oid] = monotonic()
            self.states.pop(oid, None)
            if oid in self.cards:
                self.cards[oid].update_status(
                    "Taxon changed · Reload before retrying", True
                )
            return
        if reason == SKIP_DNA_BARCODE:
            self.dna_warning.add(oid)
        text = (
            SKIP_REASON_TEXT.get(reason)
            or f"{state.replace('_',' ').capitalize()} · {name}"
        )
        self._state(oid, text, state != "cancelled")

    def close_for_shutdown(self):
        self.shutting_down = True
        self.close()

    def closeEvent(self, event):
        if self.lookups and not self.shutting_down:
            self.statusBar().showMessage(
                "Waiting for selected names to resolve. Close again when lookups finish."
            )
            event.ignore()
            return
        self.closed = True
        for batch in (self.current, *self.ahead):
            if batch:
                batch.cancelled.set()
        self.thumbs.shutdown()
        super().closeEvent(event)
