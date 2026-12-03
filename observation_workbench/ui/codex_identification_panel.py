"""Display a Codex identification and offer it to the Identify draft editor."""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from observation_workbench.services.codex_identification import (
    CodexIdentification,
    CodexIdentificationConversation,
    CodexRunOptions,
    codex_models,
)
from observation_workbench.ui.mycomap_vision_panel import IdentifyResultBrowser


class CodexIdentificationPanel(QGroupBox):
    suggestion_requested = Signal(str, str)
    id_comment_requested = Signal(str)
    popout_requested = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__("Codex identification", parent)
        self.setMaximumHeight(300)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 7, 7, 7)
        self._browser = IdentifyResultBrowser(self)
        layout.addWidget(self._browser)
        self._apply_button = QPushButton(self)
        self._apply_button.clicked.connect(self._apply_suggestion)
        actions = QHBoxLayout()
        actions.addWidget(self._apply_button)
        self._popout_button = QPushButton("Pop out / chat…", self)
        self._popout_button.clicked.connect(self.popout_requested.emit)
        actions.addWidget(self._popout_button)
        layout.addLayout(actions)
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
        self._popout_button.show()
        self.show()

    def show_error(self, message: str) -> None:
        self._result = None
        self._browser.setPlainText(message)
        self._apply_button.hide()
        self._comment_button.hide()
        self._popout_button.hide()
        self.show()

    def clear_result(self) -> None:
        self._result = None
        self._browser.clear()
        self.hide()

    def _apply_suggestion(self) -> None:
        if self._result and self._result.name:
            self.suggestion_requested.emit(
                self._result.name, self._result.apply_comment()
            )

    def _copy_to_comment(self) -> None:
        if self._result:
            self.id_comment_requested.emit(
                f"Codex identification suggestion:\n{self._result.display_text()}"
            )


class CodexIdentificationDialog(QDialog):
    followup_requested = Signal(str, object)
    refine_requested = Signal(object)
    suggestion_requested = Signal(str, str)
    id_comment_requested = Signal(str)

    def __init__(
        self,
        observation_id: int,
        conversation: CodexIdentificationConversation,
        parent: QWidget,
    ) -> None:
        super().__init__(
            parent, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint
        )
        self.observation_id = observation_id
        self.setWindowTitle(f"Codex identification · Observation #{observation_id}")
        self.resize(690, 620)
        self._busy = False
        self._conversation = conversation
        self._models = {model.slug: model for model in codex_models()}
        options = conversation.turns[-1].options

        layout = QVBoxLayout(self)
        tabs = QTabWidget(self)
        layout.addWidget(tabs, 1)

        chat = QWidget(tabs)
        chat_layout = QVBoxLayout(chat)
        self._transcript = QPlainTextEdit(chat)
        self._transcript.setReadOnly(True)
        self._transcript.setAccessibleName("Codex conversation")
        chat_layout.addWidget(self._transcript, 1)

        settings = QHBoxLayout()
        self._model = QComboBox(chat)
        self._model.addItems(self._models)
        if options.model not in self._models:
            self._model.addItem(options.model)
        self._model.setCurrentText(options.model)
        self._effort = QComboBox(chat)
        model_label = QLabel("&Model", chat)
        model_label.setBuddy(self._model)
        effort_label = QLabel("&Effort", chat)
        effort_label.setBuddy(self._effort)
        settings.addWidget(model_label)
        settings.addWidget(self._model, 1)
        settings.addWidget(effort_label)
        settings.addWidget(self._effort)
        chat_layout.addLayout(settings)
        self._set_efforts(options.effort)
        self._model.currentTextChanged.connect(
            lambda: self._set_efforts(self._effort.currentText())
        )

        self._question = QPlainTextEdit(chat)
        self._question.setAccessibleName("Follow-up message")
        self._question.setPlaceholderText(
            "Ask a follow-up or add details about the specimen…"
        )
        self._question.setMaximumHeight(90)
        self._question.textChanged.connect(self._update_send)
        chat_layout.addWidget(self._question)
        send_row = QHBoxLayout()
        self._status = QLabel(chat)
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)
        send_row.addWidget(self._status, 1)
        self._refine = QPushButton("Refine ID", chat)
        self._refine.setAutoDefault(False)
        self._refine.setToolTip(
            "Check which of Codex's candidates iNaturalist records near this "
            "observation, add the close-up crops Codex asked for, and ask Codex "
            "to revise the identification"
        )
        self._refine.clicked.connect(self._request_refine)
        send_row.addWidget(self._refine)
        self._send = QPushButton("Send", chat)
        self._send.setAutoDefault(False)
        self._send.setToolTip("Send follow-up (Ctrl+Enter)")
        self._send.clicked.connect(self._send_question)
        send_row.addWidget(self._send)
        send_shortcut = QShortcut(QKeySequence("Ctrl+Return"), self._question)
        send_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        send_shortcut.activated.connect(self._send_question)
        chat_layout.addLayout(send_row)
        tabs.addTab(chat, "Chat")

        prompts = QWidget(tabs)
        prompt_layout = QVBoxLayout(prompts)
        self._prompt_turn = QComboBox(prompts)
        self._prompt_turn.setAccessibleName("Sent prompt")
        self._prompt_turn.currentIndexChanged.connect(self._show_prompt)
        prompt_layout.addWidget(self._prompt_turn)
        self._prompt = QPlainTextEdit(prompts)
        self._prompt.setReadOnly(True)
        self._prompt.setAccessibleName("Prompt text sent to Codex")
        prompt_layout.addWidget(self._prompt, 1)
        tabs.addTab(prompts, "Sent prompts")

        actions = QHBoxLayout()
        self._apply = QPushButton(self)
        self._apply.setAutoDefault(False)
        self._apply.clicked.connect(self._apply_suggestion)
        actions.addWidget(self._apply)
        self._copy = QPushButton("Copy results to ID comment", self)
        self._copy.setAutoDefault(False)
        self._copy.clicked.connect(self._copy_to_comment)
        actions.addWidget(self._copy)
        layout.addLayout(actions)
        self.set_conversation(conversation)
        self._update_send()
        self._question.setFocus()

    def _set_efforts(self, preferred: str) -> None:
        model = self._models.get(self._model.currentText())
        self._effort.clear()
        if model:
            self._effort.addItems(model.efforts)
            if preferred not in model.efforts:
                preferred = model.default_effort
        else:
            self._effort.addItem(preferred)
        self._effort.setCurrentText(preferred)

    def set_conversation(self, conversation: CodexIdentificationConversation) -> None:
        self._conversation = conversation
        start = self._prompt_turn.count()
        for index in range(start, len(conversation.turns)):
            turn = conversation.turns[index]
            settings = f"{turn.options.model} · {turn.options.effort}"
            label = f"Follow-up {index}" if index else "Initial identification"
            self._prompt_turn.addItem(f"{label} · {settings}")
            if index:
                self._transcript.appendPlainText(f"\nYou\n{turn.question}")
                answer = turn.reply
                if turn.identification != conversation.turns[index - 1].identification:
                    answer += f"\n\nUpdated identification\n{turn.identification.display_text()}"
            else:
                answer = turn.identification.display_text()
            self._transcript.appendPlainText(f"Codex · {settings}\n{answer}")
        if len(conversation.turns) > start:
            self._transcript.moveCursor(QTextCursor.MoveOperation.End)
        name = conversation.identification.name
        self._apply.setText(f"Apply {name}")
        self._apply.setVisible(bool(name))

    def set_current_observation(self, current: bool) -> None:
        for button in (self._apply, self._copy):
            button.setEnabled(current and not self._busy)
            button.setToolTip(
                ""
                if current
                else f"Return to observation #{self.observation_id} to use this result."
            )

    def set_request_state(self, *, busy: bool = False, error: str = "") -> None:
        self._busy = busy
        self._question.setReadOnly(busy)
        self._model.setEnabled(not busy)
        self._effort.setEnabled(not busy)
        self._status.setText("Waiting for Codex…" if busy else error)
        self._update_send()

    def _show_prompt(self, index: int) -> None:
        if index >= 0:
            self._prompt.setPlainText(self._conversation.turns[index].prompt)

    def _update_send(self) -> None:
        self._send.setEnabled(
            not self._busy and bool(self._question.toPlainText().strip())
        )
        self._refine.setEnabled(not self._busy)

    def _send_question(self) -> None:
        question = self._question.toPlainText().strip()
        if question and not self._busy:
            self.followup_requested.emit(
                question,
                CodexRunOptions(self._model.currentText(), self._effort.currentText()),
            )

    def _request_refine(self) -> None:
        if not self._busy:
            self.refine_requested.emit(
                CodexRunOptions(self._model.currentText(), self._effort.currentText())
            )

    def finish_followup(
        self, conversation: CodexIdentificationConversation, *, clear_question=True
    ) -> None:
        self.set_conversation(conversation)
        if clear_question:
            self._question.clear()

    def _apply_suggestion(self) -> None:
        identification = self._conversation.identification
        self.suggestion_requested.emit(
            identification.name, identification.apply_comment()
        )

    def _copy_to_comment(self) -> None:
        self.id_comment_requested.emit(
            f"Codex identification suggestion:\n{self._conversation.identification.display_text()}"
        )
