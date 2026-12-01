"""Display a Codex identification and offer it to the Identify draft editor."""

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QGroupBox, QPushButton, QVBoxLayout

from observation_workbench.services.codex_identification import CodexIdentification
from observation_workbench.ui.mycomap_vision_panel import IdentifyResultBrowser


class CodexIdentificationPanel(QGroupBox):
    suggestion_requested = Signal(str, str)
    id_comment_requested = Signal(str)

    def __init__(self, parent=None) -> None:
        super().__init__("Codex identification", parent)
        self.setMaximumHeight(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 7, 7, 7)
        self._browser = IdentifyResultBrowser(self)
        layout.addWidget(self._browser)
        self._apply_button = QPushButton(self)
        self._apply_button.clicked.connect(self._apply_suggestion)
        layout.addWidget(self._apply_button)
        self._comment_button = QPushButton("Copy results to ID comment", self)
        self._comment_button.clicked.connect(self._copy_to_comment)
        layout.addWidget(self._comment_button)
        self._result: CodexIdentification | None = None
        self.hide()

    def show_result(self, result: CodexIdentification) -> None:
        self._result = result
        self._browser.setPlainText(result.display_text())
        self._apply_button.setText(f"Apply {result.name}")
        self._apply_button.setVisible(bool(result.name))
        self._comment_button.show()
        self.show()

    def show_error(self, message: str) -> None:
        self._result = None
        self._browser.setPlainText(message)
        self._apply_button.hide()
        self._comment_button.hide()
        self.show()

    def clear_result(self) -> None:
        self._result = None
        self._browser.clear()
        self.hide()

    def _apply_suggestion(self) -> None:
        if self._result and self._result.name:
            self.suggestion_requested.emit(self._result.name, "Suggested by Codex.")

    def _copy_to_comment(self) -> None:
        if self._result:
            self.id_comment_requested.emit(
                f"Codex identification suggestion:\n{self._result.display_text()}"
            )
