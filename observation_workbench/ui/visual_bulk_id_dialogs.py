"""Setup dialog for the Visual Bulk Identify workflow."""

from __future__ import annotations

import logging
from typing import List, Optional, Tuple

from PySide6.QtCore import QStringListModel, Qt, QThreadPool, QTimer, Slot
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.api.client import INatClient
from observation_workbench.api.observation_url import (
    ObservationURLParseError,
    ObservationURLQuery,
    extract_optional_single_taxon_id_from_observation_query,
    extract_provisional_species_name_from_observation_query,
    parse_observations_url,
)
from observation_workbench.models import StudyTaxon
from observation_workbench.services.identification_guard import (
    taxon_is_strict_ancestor_of,
)
from observation_workbench.services.visual_bulk_id import (
    MODE_IMMEDIATE,
    MODE_SELECT,
    VisualBulkConfig,
)
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui.bulk_disagree_dialogs import (
    _TargetTaxonAutocomplete,
    _TaxonResolveWorker,
)

log = logging.getLogger(__name__)


class VisualBulkSetupDialog(_TargetTaxonAutocomplete, QDialog):
    """Collect the URL, target taxon, comment and options for one grid session.

    History (recent URLs, target taxa and comments) and the last options are
    remembered in ``AppSettings.visual_bulk_state``.
    """

    def __init__(
        self,
        client: INatClient,
        settings: AppSettings,
        *,
        login: str,
        prefill_url: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Visual Bulk Identify")
        self.resize(760, 560)
        self._client = client
        self._settings = settings
        self._login = login
        self._pool = QThreadPool.globalInstance()
        self._live_signals: set = set()
        self._source_gen = 0
        self._target_gen = 0
        self._source_query: Optional[ObservationURLQuery] = None
        self._source_taxon: Optional[StudyTaxon] = None
        self._source_taxon_id: Optional[int] = None
        self._source_provisional_name = ""
        self._target_taxon_id: Optional[int] = None
        self._target_taxon_name = ""
        self._target_taxon_rank = ""
        self._target_display_label = ""
        self._target_items: List[Tuple[str, str, int, str]] = []
        state = settings.visual_bulk_state

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(8)

        intro = QLabel(
            "Review a grid of thumbnails and identify only the observations you "
            "click. Each click posts the identification below to that one "
            "observation; nothing is ever posted to an observation you did not "
            "select."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        layout.addLayout(grid)

        grid.addWidget(QLabel("Observations or Identify URL:"), 0, 0)
        self._url_combo = QComboBox()
        self._url_combo.setEditable(True)
        self._url_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._url_combo.lineEdit().setPlaceholderText(
            "https://www.inaturalist.org/observations?taxon_id=…"
        )
        for url in _str_list(state.get("urls")):
            self._url_combo.addItem(url)
        self._url_combo.setCurrentIndex(-1)
        grid.addWidget(self._url_combo, 0, 1)

        grid.addWidget(QLabel("Source taxon:"), 1, 0)
        self._source_label = QLabel("Paste a URL.")
        self._source_label.setWordWrap(True)
        grid.addWidget(self._source_label, 1, 1)

        grid.addWidget(QLabel("Identify as:"), 2, 0)
        self._target_edit = QLineEdit()
        self._target_edit.setPlaceholderText("Type and select a taxon")
        self._target_model = QStringListModel(self)
        completer = QCompleter(self._target_model, self)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        completer.setMaxVisibleItems(12)
        completer.activated[str].connect(self._on_target_selected)
        self._target_edit.setCompleter(completer)
        self._target_completer = completer
        self._target_edit.textEdited.connect(self._on_target_text_changed)
        self._pin_target_completer_popup()
        grid.addWidget(self._target_edit, 2, 1)

        self._recent_targets = [
            t
            for t in (state.get("targets") or [])
            if isinstance(t, dict) and _int(t.get("id")) and str(t.get("name") or "")
        ]
        if self._recent_targets:
            recent_row = QWidget()
            recent_layout = QHBoxLayout(recent_row)
            recent_layout.setContentsMargins(0, 0, 0, 0)
            recent_layout.setSpacing(4)
            recent_layout.addWidget(QLabel("Recent:"))
            for target in self._recent_targets[:6]:
                button = QPushButton(str(target["name"]))
                button.setToolTip(f"taxon_id {target['id']}")
                button.clicked.connect(
                    lambda _checked=False, t=target: self._choose_recent_target(t)
                )
                recent_layout.addWidget(button)
            recent_layout.addStretch(1)
            grid.addWidget(recent_row, 3, 1)

        self._relationship_label = QLabel("")
        self._relationship_label.setWordWrap(True)
        layout.addWidget(self._relationship_label)

        comment_row = QHBoxLayout()
        comment_row.addWidget(QLabel("Identification comment (optional):"))
        comment_row.addStretch(1)
        self._recent_comments = QComboBox()
        self._recent_comments.addItem("Recent comments…")
        for comment in _str_list(state.get("comments")):
            self._recent_comments.addItem(_one_line(comment), comment)
        self._recent_comments.setEnabled(self._recent_comments.count() > 1)
        self._recent_comments.activated.connect(self._apply_recent_comment)
        comment_row.addWidget(self._recent_comments)
        layout.addLayout(comment_row)
        self._comment_edit = QPlainTextEdit()
        self._comment_edit.setFixedHeight(80)
        layout.addWidget(self._comment_edit)

        self._exclude_cb = QCheckBox("Exclude observations I have already identified")
        layout.addWidget(self._exclude_cb)
        self._dna_cb = QCheckBox(
            "DNA barcode protection: ask before identifying an observation "
            "with a DNA Barcode ITS observation field"
        )
        layout.addWidget(self._dna_cb)
        self._source_cb = QCheckBox(
            "Skip an observation if its taxon no longer matches the URL's taxon "
            "when the identification is posted"
        )
        layout.addWidget(self._source_cb)

        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("Clicking a thumbnail:"))
        self._mode_immediate = QRadioButton("posts immediately")
        self._mode_select = QRadioButton("selects it; submit the selection later")
        self._mode_group = QButtonGroup(self)
        self._mode_group.addButton(self._mode_immediate)
        self._mode_group.addButton(self._mode_select)
        mode_row.addWidget(self._mode_immediate)
        mode_row.addWidget(self._mode_select)
        mode_row.addStretch(1)
        layout.addLayout(mode_row)

        self._validation_label = QLabel("")
        self._validation_label.setWordWrap(True)
        self._validation_label.setStyleSheet("QLabel { color: #e57373; }")
        layout.addWidget(self._validation_label)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._start_btn = QPushButton("Open grid")
        self._start_btn.setDefault(True)
        self._start_btn.setEnabled(False)
        buttons.addButton(self._start_btn, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.rejected.connect(self.reject)
        self._start_btn.clicked.connect(self.accept)
        layout.addWidget(buttons)

        self._url_timer = QTimer(self)
        self._url_timer.setSingleShot(True)
        self._url_timer.timeout.connect(self._validate_url)
        self._target_timer = QTimer(self)
        self._target_timer.setSingleShot(True)
        self._target_timer.timeout.connect(self._fetch_target_autocomplete)
        self._url_combo.editTextChanged.connect(self._on_url_edited)

        # Restore the last options and selections.
        self._exclude_cb.setChecked(bool(state.get("exclude_identified", False)))
        self._dna_cb.setChecked(bool(state.get("skip_dna_barcode", True)))
        self._source_cb.setChecked(bool(state.get("require_source_match", True)))
        if str(state.get("mode") or MODE_IMMEDIATE) == MODE_SELECT:
            self._mode_select.setChecked(True)
        else:
            self._mode_immediate.setChecked(True)
        comments = _str_list(state.get("comments"))
        if comments:
            self._comment_edit.setPlainText(comments[0])
        if self._recent_targets:
            last = self._recent_targets[0]
            self._set_target_taxon(
                str(last["name"]), int(last["id"]), rank=str(last.get("rank") or "")
            )
        url = prefill_url.strip() or (_str_list(state.get("urls")) or [""])[0]
        if url:
            self._url_combo.setEditText(url)
            QTimer.singleShot(0, self._validate_url)
        self._update_start_enabled()

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------

    def config(self) -> VisualBulkConfig:
        assert self._source_query is not None and self._target_taxon_id
        source = self._source_taxon
        return VisualBulkConfig(
            display_url=self._source_query.display_url,
            source_key=self._source_query.source_key,
            params=tuple(self._source_query.params),
            target_taxon_id=int(self._target_taxon_id),
            target_taxon_name=self._target_taxon_name,
            target_taxon_rank=self._target_taxon_rank,
            comment=self._comment_edit.toPlainText().strip(),
            source_taxon_id=source.taxon_id if source is not None else 0,
            source_taxon_name=source.name if source is not None else "",
            source_provisional_name=self._source_provisional_name,
            require_source_match=self._source_cb.isChecked(),
            skip_dna_barcode=self._dna_cb.isChecked(),
            exclude_identified=self._exclude_cb.isChecked(),
            mode=MODE_SELECT if self._mode_select.isChecked() else MODE_IMMEDIATE,
        )

    def accept(self) -> None:
        if not self._start_btn.isEnabled():
            return
        config = self.config()
        settings = self._settings
        settings.remember_visual_bulk_history("urls", config.display_url)
        settings.remember_visual_bulk_history(
            "targets",
            {
                "id": config.target_taxon_id,
                "name": config.target_taxon_name,
                "rank": config.target_taxon_rank,
            },
            identity=lambda item: (
                int(item.get("id") or 0) if isinstance(item, dict) else item
            ),
        )
        if config.comment:
            settings.remember_visual_bulk_history("comments", config.comment)
        settings.update_visual_bulk_state(
            exclude_identified=config.exclude_identified,
            skip_dna_barcode=config.skip_dna_barcode,
            require_source_match=config.require_source_match,
            mode=config.mode,
        )
        super().accept()

    # ------------------------------------------------------------------
    # URL / source taxon
    # ------------------------------------------------------------------

    def _on_url_edited(self, _text: str) -> None:
        # Invalidate at once so "Open grid" can never accept the previously
        # validated URL while the field already shows a different one.
        self._source_gen += 1
        self._source_query = None
        self._source_taxon = None
        self._source_taxon_id = None
        self._source_provisional_name = ""
        self._source_label.setText("Checking URL…")
        self._update_start_enabled()
        self._url_timer.start(350)

    def _choose_recent_target(self, target: dict) -> None:
        # An explicit choice wins over any autocomplete still in flight: stop
        # the debounce and make pending results stale before they arrive.
        self._target_timer.stop()
        self._target_gen += 1
        self._set_target_taxon(
            str(target["name"]), int(target["id"]), rank=str(target.get("rank") or "")
        )

    def _validate_url(self) -> None:
        self._source_gen += 1
        self._source_query = None
        self._source_taxon = None
        self._source_taxon_id = None
        self._source_provisional_name = ""
        text = self._url_combo.currentText().strip()
        if not text:
            self._source_label.setText("Paste a URL.")
            self._update_start_enabled()
            return
        try:
            query = parse_observations_url(text)
            if query is None:
                raise ObservationURLParseError(
                    "Paste an iNaturalist observations or Identify URL."
                )
            taxon_id = extract_optional_single_taxon_id_from_observation_query(query)
        except (ObservationURLParseError, ValueError) as exc:
            self._source_label.setText(str(exc))
            self._update_start_enabled()
            return
        self._source_query = query
        if taxon_id is None:
            provisional = extract_provisional_species_name_from_observation_query(query)
            self._source_provisional_name = provisional or ""
            self._source_label.setText(
                f"Provisional Species Name from URL: {provisional}"
                if provisional
                else "No single taxon_id in the URL, so there is no source-taxon check."
            )
            self._update_start_enabled()
            return
        self._source_taxon_id = taxon_id
        self._source_label.setText(f"Resolving taxon_id {taxon_id}…")
        gen = self._source_gen
        worker = _TaxonResolveWorker(
            self._client, taxon_id, gen, lambda: self._source_gen
        )
        sigs = worker.signals
        self._live_signals.add(sigs)
        sigs.resolved.connect(
            lambda taxon, s=sigs: (
                self._live_signals.discard(s),
                self._on_source(taxon),
            )
        )
        sigs.error.connect(
            lambda msg, s=sigs: (
                self._live_signals.discard(s),
                self._source_label.setText(
                    f"Could not resolve the source taxon: {msg}"
                ),
            )
        )
        self._pool.start(worker)
        self._update_start_enabled()

    @Slot(object)
    def _on_source(self, taxon: StudyTaxon) -> None:
        self._source_taxon = taxon
        rank = f" ({taxon.rank})" if taxon.rank else ""
        self._source_label.setText(f"{taxon.name}{rank} — taxon_id {taxon.taxon_id}")
        self._update_start_enabled()

    # ------------------------------------------------------------------
    # Target / validation
    # ------------------------------------------------------------------

    def _after_target_changed(self) -> None:
        self._update_start_enabled()

    def _apply_recent_comment(self, index: int) -> None:
        if index <= 0:
            return
        self._comment_edit.setPlainText(
            str(self._recent_comments.itemData(index) or "")
        )
        self._recent_comments.setCurrentIndex(0)

    def _update_start_enabled(self) -> None:
        problems: list[str] = []
        if not self._login:
            problems.append("Sign in to iNaturalist first.")
        if self._source_query is None:
            problems.append("Enter a valid observations or Identify URL.")
        if not self._target_taxon_id:
            problems.append("Select the taxon to identify as from the autocomplete.")
        has_source = self._source_taxon_id is not None or bool(
            self._source_provisional_name
        )
        self._source_cb.setEnabled(has_source)
        self._relationship_label.setText(self._relationship_text())
        if (
            self._source_taxon is not None
            and self._target_taxon_id
            and self._source_taxon.taxon_id == self._target_taxon_id
        ):
            problems.append("The target taxon is the URL's own taxon.")
        if self._source_taxon_id is not None and self._source_taxon is None:
            problems.append("Waiting for the source taxon to resolve…")
        self._validation_label.setText(" ".join(problems))
        self._start_btn.setEnabled(not problems)

    def _relationship_text(self) -> str:
        if not self._target_taxon_id:
            return ""
        source = self._source_taxon
        if source is not None and taxon_is_strict_ancestor_of(
            source, self._target_taxon_id
        ):
            return (
                f"{self._target_taxon_name} is an ancestor of {source.name}: each click "
                "posts an <b>explicit disagreement</b> at the coarser taxon."
            )
        return (
            f"Each click posts a normal identification of "
            f"<b>{self._target_taxon_name}</b>. Where the observation's taxon is "
            "outside it, the identification conflicts with the current name. "
            "The type is re-checked per observation just before posting."
        )


def _str_list(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str) and item.strip()]


def _one_line(text: str, limit: int = 60) -> str:
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 1] + "…"


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
