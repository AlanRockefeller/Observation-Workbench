"""Setup dialog for MycoMap Vision Bulk Identify."""

from __future__ import annotations

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
)

from observation_workbench.api.observation_url import (
    ObservationURLParseError,
    ObservationURLQuery,
    parse_observations_url,
)
from observation_workbench.services.vision_bulk_id import (
    FIT_SCREEN_BATCH,
    MAX_BATCH_SIZE,
    MAX_PREFETCH,
    MIN_BATCH_SIZE,
    ORDER_NEWEST,
    ORDER_OLDEST,
    VisionBulkConfig,
    clamp_batch_size,
    progress_key,
)
from observation_workbench.storage.settings import AppSettings

SOURCE_MINE = "mine"
SOURCE_URL = "url"


class VisionBulkSetupDialog(QDialog):
    """Choose which observations to run through MycoMap Vision."""

    def __init__(
        self,
        settings: AppSettings,
        *,
        login: str,
        prefill_url: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("MycoMap Vision Bulk Identify")
        self.resize(720, 480)
        self._settings = settings
        self._login = login
        self._query: ObservationURLQuery | None = None
        state = settings.vision_bulk_state

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(8)
        intro = QLabel(
            "Load a batch of observations, let MycoMap Vision identify each one, "
            "and review them as cards sorted from most to least confident. "
            "Click a photo to inspect it. Clicking a suggestion posts that name "
            "<b>without a comment</b>. Nothing is posted to a card you do not "
            "click. Next and Skip batch remember reviewed observations across searches for this account."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._mine_radio = QRadioButton(
            "Fungi I have identified before (re-check my past identifications)"
        )
        self._url_radio = QRadioButton("Observations or Identify URL:")
        group = QButtonGroup(self)
        group.addButton(self._mine_radio)
        group.addButton(self._url_radio)
        layout.addWidget(self._mine_radio)
        url_row = QHBoxLayout()
        url_row.addWidget(self._url_radio)
        self._url_combo = QComboBox()
        self._url_combo.setEditable(True)
        self._url_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._url_combo.lineEdit().setPlaceholderText(
            "https://www.inaturalist.org/observations?taxon_id=…"
        )
        urls = state.get("urls")
        for url in urls if isinstance(urls, list) else []:
            if isinstance(url, str) and url.strip():
                self._url_combo.addItem(url)
        self._url_combo.setCurrentIndex(-1)
        url_row.addWidget(self._url_combo, 1)
        layout.addLayout(url_row)
        self._url_status = QLabel("")
        self._url_status.setWordWrap(True)
        self._url_status.setStyleSheet("QLabel { color: #9e9e9e; }")
        layout.addWidget(self._url_status)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        layout.addLayout(grid)
        grid.addWidget(QLabel("Order:"), 0, 0)
        self._order_combo = QComboBox()
        self._order_combo.addItem("Newest observations first", ORDER_NEWEST)
        self._order_combo.addItem("Oldest observations first", ORDER_OLDEST)
        grid.addWidget(self._order_combo, 0, 1)
        grid.addWidget(QLabel("Batch size:"), 1, 0)
        self._batch_spin = QSpinBox()
        self._batch_spin.setRange(MIN_BATCH_SIZE - 1, MAX_BATCH_SIZE)
        # The value just below the minimum stands for "fit the screen".
        self._batch_spin.setSpecialValueText("Auto (20–30)")
        self._batch_spin.setToolTip(
            "Auto requests 20–30 observations based on window and card size. "
            "Matching IDs are hidden, so fewer cards may appear."
        )
        grid.addWidget(self._batch_spin, 1, 1)
        grid.setColumnStretch(2, 1)

        self._exclude_cb = QCheckBox("Skip observations I have already identified")
        layout.addWidget(self._exclude_cb)
        self._dna_cb = QCheckBox(
            "DNA barcode protection: ask before identifying an observation with "
            "a DNA Barcode ITS observation field"
        )
        layout.addWidget(self._dna_cb)
        self._prefetch = QSpinBox()
        self._prefetch.setRange(0, MAX_PREFETCH)
        self._prefetch.setSpecialValueText("Off")
        grid.addWidget(QLabel("Prefetch batches:"), 2, 0)
        grid.addWidget(self._prefetch, 2, 1)
        grid.addWidget(QLabel("Uses Vision allowance even if you stop early."), 2, 2)
        self._resume_cb = QCheckBox("Continue where I left off")
        layout.addWidget(self._resume_cb)

        self._validation = QLabel("")
        self._validation.setWordWrap(True)
        self._validation.setStyleSheet("QLabel { color: #e57373; }")
        layout.addWidget(self._validation)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._start_btn = QPushButton("Start")
        self._start_btn.setDefault(True)
        buttons.addButton(self._start_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.rejected.connect(self.reject)
        self._start_btn.clicked.connect(self.accept)
        layout.addWidget(buttons)

        # Restore the last options.
        source = str(state.get("source") or SOURCE_MINE)
        prefill = prefill_url.strip()
        if prefill or source == SOURCE_URL:
            self._url_radio.setChecked(True)
        else:
            self._mine_radio.setChecked(True)
        url = prefill or (
            self._url_combo.itemText(0) if self._url_combo.count() else ""
        )
        if url:
            self._url_combo.setEditText(url)
        self._orders = {
            SOURCE_MINE: state.get("mine_order", ORDER_OLDEST),
            SOURCE_URL: state.get("url_order", ORDER_NEWEST),
        }
        self._select_source()
        batch = clamp_batch_size(state.get("batch_size", FIT_SCREEN_BATCH))
        self._batch_spin.setValue(batch if batch else MIN_BATCH_SIZE - 1)
        self._exclude_cb.setChecked(bool(state.get("exclude_identified", False)))
        self._dna_cb.setChecked(bool(state.get("skip_dna_barcode", True)))
        count = state.get("prefetch_count", 1)
        self._prefetch.setValue(
            count if isinstance(count, int) and 0 <= count <= MAX_PREFETCH else 1
        )

        self._url_timer = QTimer(self)
        self._url_timer.setSingleShot(True)
        self._url_timer.timeout.connect(self._refresh)
        self._url_combo.editTextChanged.connect(lambda _t: self._url_timer.start(300))
        self._url_combo.lineEdit().textEdited.connect(
            lambda _t: self._url_radio.setChecked(True)
        )
        self._exclude_cb.toggled.connect(self._refresh)
        self._mine_radio.toggled.connect(self._select_source)
        self._order_combo.currentIndexChanged.connect(self._order_changed)
        self._refresh()

    # ------------------------------------------------------------------

    def _select_source(self):
        source = self._source()
        noun = "identifications" if source == SOURCE_MINE else "observations"
        self._order_combo.blockSignals(True)
        self._order_combo.setItemText(0, f"Newest {noun} first")
        self._order_combo.setItemText(1, f"Oldest {noun} first")
        self._order_combo.setCurrentIndex(
            0 if self._orders[source] == ORDER_NEWEST else 1
        )
        self._order_combo.blockSignals(False)
        self._refresh()

    def _order_changed(self):
        self._orders[self._source()] = self._order()
        self._refresh()

    def _source(self) -> str:
        return SOURCE_MINE if self._mine_radio.isChecked() else SOURCE_URL

    def _current_query(self) -> tuple[ObservationURLQuery | None, str]:
        if self._source() == SOURCE_MINE:
            query = ObservationURLQuery(
                display_url=f"https://www.inaturalist.org/identifications?user_login={self._login}&taxon_id=47170&current=any",
                source_key=f"identification-history:{self._login.casefold()}",
                params=[],
            )
            return query, ""
        text = self._url_combo.currentText().strip()
        if not text:
            return None, "Paste an iNaturalist observations or Identify URL."
        try:
            query = parse_observations_url(text)
        except (ObservationURLParseError, ValueError) as exc:
            return None, str(exc)
        if query is None:
            return None, "Paste an iNaturalist observations or Identify URL."
        return query, ""

    def _order(self) -> str:
        return str(self._order_combo.currentData() or ORDER_NEWEST)

    def _refresh(self) -> None:
        query, problem = self._current_query()
        self._query = query
        self._url_combo.setEnabled(True)
        self._exclude_cb.setEnabled(self._source() == SOURCE_URL)
        if self._source() == SOURCE_MINE:
            self._url_status.setText(
                "Batches follow your fungal IDs, including withdrawn IDs. "
                "The app hides and remembers observations where your current ID "
                "matches or is more specific than Vision’s main answer or top species."
            )
        elif query is not None:
            self._url_status.setText(f"Query: {query.display_url}")
        else:
            self._url_status.setText(problem)
        problems: list[str] = []
        if not self._login:
            problems.append("Sign in to iNaturalist first.")
        if not self._settings.mycomap_vision_token:
            problems.append(
                "Add your MycoMap Vision token under Settings → MycoMap Vision."
            )
        if query is None:
            problems.append(problem)
        self._validation.setText(" ".join(problems))
        self._start_btn.setEnabled(not problems)
        exclude = self._source() == SOURCE_URL and self._exclude_cb.isChecked()
        progress = (
            self._settings.vision_bulk_progress(
                progress_key(self._login, query.source_key, self._order(), exclude)
            )
            if query is not None
            else {}
        )
        batch = int(progress.get("batch") or 0) if progress else 0
        if getattr(self, "_resume_key", None) != (query, self._order(), exclude):
            self._resume_key = (query, self._order(), exclude)
            self._resume_cb.setChecked(batch > 1)
        self._resume_cb.setEnabled(batch > 1)
        self._resume_cb.setText(
            f"Continue where I left off (batch {batch})"
            if batch > 1
            else "Continue where I left off"
        )

    def config(self) -> VisionBulkConfig:
        query = self._query
        assert query is not None
        order = self._order()
        start_cursor, start_batch = 0, 1
        if self._resume_cb.isEnabled() and self._resume_cb.isChecked():
            progress = self._settings.vision_bulk_progress(
                progress_key(
                    self._login,
                    query.source_key,
                    order,
                    self._source() == SOURCE_URL and self._exclude_cb.isChecked(),
                )
            )
            start_cursor = int(progress.get("cursor") or 0)
            start_batch = max(1, int(progress.get("batch") or 1))
        batch = self._batch_spin.value()
        mine = self._source() == SOURCE_MINE
        return VisionBulkConfig(
            display_url=query.display_url,
            source_key=query.source_key,
            params=tuple((str(k), str(v)) for k, v in query.params),
            history=mine,
            source_label="My past identifications" if mine else query.display_url,
            order=order,
            batch_size=clamp_batch_size(batch if batch >= MIN_BATCH_SIZE else 0),
            skip_dna_barcode=self._dna_cb.isChecked(),
            exclude_identified=self._exclude_cb.isChecked() and not mine,
            prefetch_count=self._prefetch.value(),
            start_cursor=start_cursor,
            start_batch_number=start_batch,
        )

    def accept(self) -> None:
        self._refresh()
        if not self._start_btn.isEnabled():
            return
        config = self.config()
        if self._source() == SOURCE_URL:
            self._settings.remember_vision_bulk_url(config.display_url)
        self._settings.update_vision_bulk_state(
            source=self._source(),
            mine_order=self._orders[SOURCE_MINE],
            url_order=self._orders[SOURCE_URL],
            batch_size=config.batch_size,
            skip_dna_barcode=config.skip_dna_barcode,
            exclude_identified=self._exclude_cb.isChecked(),
            prefetch_count=config.prefetch_count,
        )
        super().accept()
