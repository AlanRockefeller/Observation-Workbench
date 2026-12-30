"""Setup and name-choice dialogs for DNA + Vision ID."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
)

from observation_workbench.api.client import INatClient
from observation_workbench.api.observation_url import (
    ObservationURLParseError,
    parse_observations_url,
)
from observation_workbench.services import mycomap_barcodes as barcodes
from observation_workbench.services.dna_vision import (
    DEFAULT_AUTO_COUNT,
    DEFAULT_CUTOFF,
    SOURCE_INAT,
    SOURCE_LABELS,
    SOURCE_MO,
    Target,
)
from observation_workbench.services.dna_vision_store import (
    NEEDS_REVIEW,
    POSTED,
    DNAVisionStore,
)
from observation_workbench.services.local_taxonomy import LocalTaxonomy
from observation_workbench.storage.settings import AppSettings
from observation_workbench.ui.taxon_autocomplete import TaxonAutocompleteField

MAX_AUTO_COUNT = 5000


@dataclass(frozen=True)
class DNAVisionConfig:
    source: str
    cutoff: int
    auto_count: int
    params: tuple[tuple[str, str], ...] = ()
    sound: bool = True
    mo_login: str = ""
    mo_api_key: str = ""
    mo_observer: str = ""
    # True stores the key once it has been checked, False forgets a stored one.
    mo_remember_key: bool = False


def _int(value: object, default: int, low: int, high: int) -> int:
    return max(low, min(high, value)) if type(value) is int else default


class DNAVisionSetupDialog(QDialog):
    """Choose the site, the cutoff score and how many to identify automatically."""

    def __init__(
        self,
        settings: AppSettings,
        store: DNAVisionStore,
        *,
        login: str,
        mo_user_id: int = 0,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("DNA + Vision ID")
        self.resize(680, 560)
        self._settings, self._store, self._login = settings, store, login
        self._mo_user_id = int(mo_user_id)
        state = settings.dna_vision_state

        layout = QVBoxLayout(self)
        intro = QLabel(
            "Finds observations with an ITS barcode, names the barcode with MycoMap’s "
            "validated sequences, and asks MycoMap Vision about the photos. When both "
            "give the same name and the score reaches your cutoff, <b>the "
            "identification is posted without asking</b> while you watch. Everything "
            "else waits for your decision. You can correct or delete any of them. A linked "
            "record on the other site gets the same ID if Vision sees the same fungus there."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        row = QHBoxLayout()
        self._inat = QRadioButton(SOURCE_LABELS[SOURCE_INAT])
        self._mo = QRadioButton(SOURCE_LABELS[SOURCE_MO])
        group = QButtonGroup(self)
        for button in (self._inat, self._mo):
            group.addButton(button)
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)

        form = QFormLayout()
        layout.addLayout(form)
        self._cutoff = QSpinBox()
        self._cutoff.setRange(1, 100)
        self._cutoff.setValue(_int(state.get("cutoff"), DEFAULT_CUTOFF, 1, 100))
        self._cutoff.setToolTip(
            "Observations scoring below this wait for you. Some always do, such as "
            "those you have identified before or with a barcode match under 99.5%."
        )
        form.addRow("Identify automatically at a score of", self._cutoff)
        self._count = QSpinBox()
        self._count.setRange(0, MAX_AUTO_COUNT)
        self._count.setSpecialValueText("None, only review what is waiting")
        self._count.setValue(
            _int(state.get("auto_count"), DEFAULT_AUTO_COUNT, 0, MAX_AUTO_COUNT)
        )
        form.addRow("Stop after this many automatic IDs", self._count)
        self._sound = QCheckBox("Play a sound when they are done")
        self._sound.setChecked(state.get("sound") is not False)
        form.addRow("", self._sound)

        self._inat_box = QGroupBox("Only observations in this search (optional)")
        inat = QVBoxLayout(self._inat_box)
        self._url = QLineEdit(str(state.get("url") or ""))
        self._url.setPlaceholderText(
            "iNaturalist observations URL. Leave empty for all fungi with a DNA Barcode ITS field"
        )
        inat.addWidget(self._url)
        layout.addWidget(self._inat_box)

        self._mo_box = QGroupBox()
        mo = QFormLayout(self._mo_box)
        self._mo_login = QLineEdit(settings.reconciliation_last_mo_login)
        mo.addRow("Username", self._mo_login)
        self._stored_key = (
            settings.reconciliation_mo_api_key(self._mo_user_id) if self._mo_user_id else ""
        )
        self._mo_key = QLineEdit(self._stored_key)
        self._mo_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._mo_key.setPlaceholderText("From your MO preferences → API keys")
        mo.addRow("API key", self._mo_key)
        self._mo_remember = QCheckBox("Remember the key on this computer (stored as plain text)")
        self._mo_remember.setChecked(bool(self._mo_key.text()))
        mo.addRow("", self._mo_remember)
        self._mo_observer = QLineEdit(str(state.get("mo_observer") or ""))
        self._mo_observer.setPlaceholderText("Everyone")
        mo.addRow("Only observations by", self._mo_observer)
        self._mo_form = mo
        layout.addWidget(self._mo_box)

        self._status = QLabel()
        self._status.setWordWrap(True)
        layout.addWidget(self._status)
        self._problem = QLabel()
        self._problem.setWordWrap(True)
        self._problem.setStyleSheet("QLabel { color: #e57373; }")
        layout.addWidget(self._problem)
        layout.addStretch(1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._start = QPushButton("Start")
        self._start.setDefault(True)
        buttons.addButton(self._start, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        (self._mo if state.get("source") == SOURCE_MO else self._inat).setChecked(True)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._refresh)
        self._inat.toggled.connect(self._refresh)
        for edit in (self._url, self._mo_login, self._mo_key):
            edit.textChanged.connect(lambda _text: self._timer.start(200))
        self._refresh()

    def _source(self) -> str:
        return SOURCE_MO if self._mo.isChecked() else SOURCE_INAT

    def _refresh(self) -> None:
        source = self._source()
        self._inat_box.setVisible(source == SOURCE_INAT)
        self._mo_box.setTitle(
            "Mushroom Observer account"
            if source == SOURCE_MO
            else "Mushroom Observer account, to identify linked records there too (optional)"
        )
        self._mo_form.setRowVisible(self._mo_observer, source == SOURCE_MO)
        account = self._login if source == SOURCE_INAT else self._mo_login.text().strip()
        lines = []
        if account:
            counts = self._store.counts(source, account)
            waiting = counts.pop(NEEDS_REVIEW, 0)
            posted = sum(counts.get(s, 0) for s in POSTED)
            lines.append(
                f"Reviewed on {SOURCE_LABELS[source]} so far: {sum(counts.values()):,} "
                f"({posted:,} identified). Waiting for you: {waiting:,}."
            )
        if source == SOURCE_MO:
            lines.append(
                f"Linked iNaturalist observations are identified as {self._login}."
                if self._login
                else "Sign in to iNaturalist first to identify linked observations there too."
            )
        elif not self._mo_login.text().strip() or not self._mo_key.text().strip():
            lines.append("Linked Mushroom Observer records will be left alone.")
        database = barcodes.status()
        lines.append(
            f"MycoMap’s barcodes: version {database['version']}"
            + (", will be updated in the background." if database["stale"] else ".")
            if database["ready"]
            else "MycoMap’s barcode database will be downloaded first (about 45 MB, plus "
            "300 MB for NCBI BLAST+ if it isn’t installed)."
        )
        self._status.setText("\n".join(lines))
        problem = self._problem_text(source)
        self._problem.setText(problem)
        self._start.setEnabled(not problem)

    def _problem_text(self, source: str) -> str:
        if not self._settings.mycomap_vision_token:
            return "Add your MycoMap Vision token under Settings → MycoMap Vision."
        if source == SOURCE_MO:
            if not self._mo_login.text().strip() or not self._mo_key.text().strip():
                return "Enter your Mushroom Observer username and API key."
            return ""
        if not self._login:
            return "Sign in to iNaturalist first."
        if self._mo_key.text().strip() and not self._mo_login.text().strip():
            return "Enter the Mushroom Observer username that the API key belongs to."
        try:
            self._params()
        except (ObservationURLParseError, ValueError) as exc:
            return str(exc)
        return ""

    def _params(self) -> tuple[tuple[str, str], ...]:
        text = self._url.text().strip()
        if not text:
            return ()
        query = parse_observations_url(text)
        if query is None:
            raise ValueError("That isn’t an iNaturalist observations URL.")
        return tuple((str(k), str(v)) for k, v in query.params)

    def config(self) -> DNAVisionConfig:
        source = self._source()
        return DNAVisionConfig(
            source=source,
            cutoff=self._cutoff.value(),
            auto_count=self._count.value(),
            params=self._params() if source == SOURCE_INAT else (),
            sound=self._sound.isChecked(),
            mo_login=self._mo_login.text().strip(),
            mo_api_key=self._mo_key.text().strip(),
            mo_observer=self._mo_observer.text().strip(),
            mo_remember_key=self._mo_remember.isChecked(),
        )

    def accept(self) -> None:
        self._refresh()
        if not self._start.isEnabled():
            return
        if (
            self._mo_key.text().strip()
            and self._mo_remember.isChecked()
            and self._mo_key.text().strip() != self._stored_key
            and not confirm_plaintext_key(self)
        ):
            return
        self._settings.update_dna_vision_state(
            source=self._source(),
            cutoff=self._cutoff.value(),
            auto_count=self._count.value(),
            sound=self._sound.isChecked(),
            url=self._url.text().strip(),
            mo_observer=self._mo_observer.text().strip(),
        )
        super().accept()


class ChooseNameDialog(QDialog):
    """Pick any other name. iNaturalist names come from its list; Mushroom Observer
    names are typed and checked before anything is posted."""

    def __init__(
        self,
        source: str,
        *,
        obs_id: int,
        replaces: str,
        client: INatClient,
        taxonomy: LocalTaxonomy | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Name for {SOURCE_LABELS[source]} #{obs_id}")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        text = f"This replaces your ID of {replaces}." if replaces else "Post this name:"
        layout.addWidget(QLabel(text))
        self._field: TaxonAutocompleteField | None = None
        self._edit: QLineEdit | None = None
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._ok = buttons.addButton("Identify", QDialogButtonBox.ButtonRole.AcceptRole)
        self._ok.setEnabled(False)
        if source == SOURCE_INAT:
            self._field = TaxonAutocompleteField(client, self, local_taxonomy=taxonomy)
            self._field.selection_changed.connect(
                lambda _item: self._ok.setEnabled(self._field.has_selection)
            )
            layout.addWidget(self._field)
            self._field.focus_editor()
        else:
            self._edit = QLineEdit()
            self._edit.setPlaceholderText("Scientific name, exactly as on Mushroom Observer")
            self._edit.textChanged.connect(lambda t: self._ok.setEnabled(bool(t.strip())))
            layout.addWidget(self._edit)
            self._edit.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def target(self) -> Target | None:
        item = self._field.selected_item if self._field else None
        return Target(item.taxon_id, item.scientific_name, item.rank) if item else None

    def typed_name(self) -> str:
        return self._edit.text().strip() if self._edit else ""

    def done(self, result: int) -> None:
        if self._field:
            self._field.shutdown()
        super().done(result)


def confirm_plaintext_key(parent) -> bool:
    return (
        QMessageBox.warning(
            parent,
            "Plaintext credential storage",
            "This stores the Mushroom Observer API key as plain text in this app’s "
            "settings file. Anyone able to read that file can use the key. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        == QMessageBox.StandardButton.Yes
    )
