"""Banner showing the current observation's action-plan row in Identify."""

from __future__ import annotations

from typing import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

KIND_READY = "ready"
KIND_DONE = "done"
KIND_SUBMITTED = "submitted"
KIND_WAITING = "waiting"
KIND_NOT_PLANNED = "not_planned"

# (background, accent stripe, status text). The banner always has a light
# background, so every label gets an explicit dark colour rather than the
# theme's text colour, which is light under dark themes. Text colours are at
# least 6:1 against their background.
_KIND_COLOURS = {
    KIND_READY: ("#e8f2ec", "#2f7a4a", "#1e5a34"),
    KIND_DONE: ("#eceff3", "#6b7480", "#4a525c"),
    KIND_SUBMITTED: ("#e6eefb", "#2f5fa8", "#234a85"),
    KIND_WAITING: ("#fdf3e1", "#b07a12", "#7a5200"),
    KIND_NOT_PLANNED: ("#eceff3", "#6b7480", "#4a525c"),
}
_TITLE_COLOUR = "#3d4450"
_TEXT_COLOUR = "#1f2328"


class IdentifyPlanBanner(QFrame):
    """What the plan would post here, re-checked against fresh details.

    The banner never posts. Its button asks the window to open the normal Add
    ID or Comment dialog pre-filled, where the user presses Submit.
    """

    apply_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("identifyPlanBanner")
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(3)

        top = QHBoxLayout()
        self._title = QLabel(self)
        self._title.setTextFormat(Qt.TextFormat.PlainText)
        top.addWidget(self._title, 1)
        self._apply_button = QPushButton("Review and post… (P)", self)
        self._apply_button.setToolTip(
            "Open Add ID or Comment pre-filled with this plan row. "
            "Nothing is posted until you press Submit there."
        )
        self._apply_button.clicked.connect(self.apply_requested.emit)
        top.addWidget(self._apply_button, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top)

        self._action = QLabel(self)
        self._action.setTextFormat(Qt.TextFormat.PlainText)
        self._action.setWordWrap(True)
        font = self._action.font()
        font.setPointSize(font.pointSize() + 3)
        font.setBold(True)
        self._action.setFont(font)
        layout.addWidget(self._action)

        self._state = QLabel(self)
        self._state.setTextFormat(Qt.TextFormat.PlainText)
        self._state.setWordWrap(True)
        layout.addWidget(self._state)

        self._warnings = QLabel(self)
        self._warnings.setTextFormat(Qt.TextFormat.PlainText)
        self._warnings.setWordWrap(True)
        self._warnings.setStyleSheet("QLabel { color: #8a4b08; }")
        layout.addWidget(self._warnings)

        self._note = QLabel(self)
        self._note.setTextFormat(Qt.TextFormat.PlainText)
        self._note.setWordWrap(True)
        self._note.setStyleSheet("QLabel { color: #4a4a4a; font-style: italic; }")
        layout.addWidget(self._note)

        self._body = QPlainTextEdit(self)
        self._body.setReadOnly(True)
        self._body.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._body.setMaximumHeight(84)
        self._body.setPlaceholderText("(no text)")
        layout.addWidget(self._body)

    @property
    def apply_enabled(self) -> bool:
        return self._apply_button.isEnabled()

    def state_text(self) -> str:
        return self._state.text()

    def body_text(self) -> str:
        return self._body.toPlainText()

    def warnings_text(self) -> str:
        return self._warnings.text()

    def set_content(
        self,
        *,
        title: str,
        action: str,
        kind: str,
        state: str,
        body: str = "",
        warnings: Sequence[str] = (),
        note: str = "",
        apply_enabled: bool = False,
    ) -> None:
        background, accent, status = _KIND_COLOURS.get(
            kind, _KIND_COLOURS[KIND_NOT_PLANNED]
        )
        self.setStyleSheet(
            f"QFrame#identifyPlanBanner {{ background: {background}; "
            f"border-left: 5px solid {accent}; }}"
            f"QFrame#identifyPlanBanner QPlainTextEdit {{ background: #ffffff; "
            f"color: {_TEXT_COLOUR}; border: 1px solid #c9ced6; }}"
        )
        self._title.setStyleSheet(f"QLabel {{ color: {_TITLE_COLOUR}; }}")
        self._action.setStyleSheet(f"QLabel {{ color: {_TEXT_COLOUR}; }}")
        self._title.setText(title)
        self._action.setText(action)
        self._action.setVisible(bool(action))
        self._state.setText(state)
        self._state.setStyleSheet(f"QLabel {{ color: {status}; font-weight: 600; }}")
        self._warnings.setText("\n".join(f"⚠ {w}" for w in warnings))
        self._warnings.setVisible(bool(warnings))
        self._note.setText(f"Note: {note}" if note else "")
        self._note.setVisible(bool(note))
        self._body.setPlainText(body)
        self._body.setVisible(bool(body))
        self._apply_button.setEnabled(apply_enabled)
