"""AI-based summary and Q&A for the currently open PDF."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ...core.ai import (
    chat_with_pdf,
    load_ai_config,
    load_ai_profiles,
    select_ai_profile,
)
from ...core.worker import TaskPool
from .. import i18n


class ChatInput(QPlainTextEdit):
    sendRequested = Signal()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not (
            event.modifiers() & Qt.ShiftModifier
        ):
            event.accept()
            self.sendRequested.emit()
            return
        super().keyPressEvent(event)


class AIAssistantPanel(QWidget):
    def __init__(self, parent, doc) -> None:
        super().__init__(parent)
        self._main_window = parent
        self.doc = doc
        self._pdf_text = None
        self._messages = []
        self.setMinimumWidth(330)

        layout = QVBoxLayout(self)
        model_row = QHBoxLayout()
        model_row.addWidget(QLabel(i18n.translate("模型")))
        self.model_combo = QComboBox()
        self.refresh_models()
        self.model_combo.currentIndexChanged.connect(self._model_changed)
        model_row.addWidget(self.model_combo, 1)
        settings_button = QPushButton(i18n.translate("模型设置"))
        settings_button.clicked.connect(self._open_model_settings)
        model_row.addWidget(settings_button)
        layout.addLayout(model_row)

        notice = QLabel(
            i18n.translate(
                "本功能会提取当前 PDF 的文本并发送到你配置的模型服务。"
                "扫描件或图片中的文字可能无法识别。"
            )
        )
        notice.setWordWrap(True)
        layout.addWidget(notice)

        self.consent = QCheckBox(
            i18n.translate("我了解发送问题时会将 PDF 提取文本发送给所配置的模型服务")
        )
        layout.addWidget(self.consent)

        self.conversation = QPlainTextEdit()
        self.conversation.setReadOnly(True)
        self.conversation.setPlaceholderText(
            i18n.translate("关于当前 PDF 的问题和 AI 回复会显示在这里")
        )
        layout.addWidget(self.conversation, 1)

        self.request_status = QLabel("")
        self.request_status.setWordWrap(True)
        layout.addWidget(self.request_status)
        self.request_progress = QProgressBar()
        self.request_progress.setRange(0, 0)
        self.request_progress.hide()
        layout.addWidget(self.request_progress)

        self.question = ChatInput()
        self.question.setPlaceholderText(
            i18n.translate("输入问题，Enter 发送；Shift+Enter 换行")
        )
        self.question.setMaximumHeight(110)
        self.question.sendRequested.connect(self.ask)
        layout.addWidget(self.question)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.summary_button = QPushButton(i18n.translate("总结 PDF"))
        self.ask_button = QPushButton(i18n.translate("发送"))
        self.ask_button.setProperty("primary", True)
        self.summary_button.clicked.connect(self.summarize)
        self.ask_button.clicked.connect(self.ask)
        buttons.addWidget(self.summary_button)
        buttons.addWidget(self.ask_button)
        layout.addLayout(buttons)

    def refresh_models(self) -> None:
        profiles, selected = load_ai_profiles()
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for profile in profiles:
            self.model_combo.addItem(profile.name, profile.profile_id)
        index = self.model_combo.findData(selected)
        self.model_combo.setCurrentIndex(max(0, index))
        self.model_combo.blockSignals(False)

    def _model_changed(self, _index) -> None:
        profile_id = self.model_combo.currentData()
        if profile_id:
            select_ai_profile(profile_id)

    def _open_model_settings(self) -> None:
        opener = getattr(self._main_window, "open_ai_settings", None)
        if opener is not None:
            opener()
            self.refresh_models()

    def summarize(self) -> None:
        self._submit("请用中文总结这份 PDF，先概括主题，再列出主要信息和关键结论。")

    def ask(self) -> None:
        prompt = self.question.toPlainText().strip()
        if not prompt:
            QMessageBox.information(self, i18n.translate("AI 对话"), i18n.translate("请先输入问题。"))
            return
        self._submit(prompt)

    def _submit(self, prompt: str) -> None:
        if not self.consent.isChecked():
            QMessageBox.information(
                self,
                i18n.translate("需要确认"),
                i18n.translate("请先确认 PDF 文本将发送到你配置的模型服务。"),
            )
            return
        if self._pdf_text is None:
            try:
                with self.doc.lock:
                    self._pdf_text = "\n\n".join(
                        self.doc.fitz_doc.load_page(index).get_text("text")
                        for index in range(self.doc.fitz_doc.page_count)
                    )
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, i18n.translate("读取 PDF 失败"), str(exc))
                return
            if not self._pdf_text.strip():
                self._pdf_text = None
                QMessageBox.information(
                    self, i18n.translate("没有可提取的文字"),
                    i18n.translate("这份 PDF 没有可提取的文字。图片扫描件暂不支持 AI 文字识别。"),
                )
                return
            max_chars = 100_000
            if len(self._pdf_text) > max_chars:
                self._pdf_text = self._pdf_text[:max_chars] + "\n\n[文档过长，后续内容已截断]"
        config = load_ai_config(self.model_combo.currentData())
        self.summary_button.setEnabled(False)
        self.ask_button.setEnabled(False)
        self.question.setEnabled(False)
        self.request_status.setText(i18n.translate("等待模型回复…"))
        self.request_progress.show()

        def done(text: str) -> None:
            self._messages.extend([
                {"role": "user", "content": prompt},
                {"role": "assistant", "content": text},
            ])
            self.conversation.appendPlainText(
                f"👤 {i18n.translate('你')}：\n{prompt}\n\n"
                f"🤖 AI：\n{text}\n\n{'─' * 48}"
            )
            self.question.clear()
            self._set_busy(False)
            self.request_status.setText(i18n.translate("回复已完成。"))

        def failed(detail: str) -> None:
            first_line = next((line.strip() for line in detail.splitlines() if line.strip()), "未知错误")
            self.conversation.appendPlainText(f"AI 请求失败：\n{first_line}\n\n{'─' * 48}")
            self._set_busy(False)
            self.request_status.setText(f"{i18n.translate('请求失败')}：{first_line}")

        self._worker = TaskPool.instance().submit(
            chat_with_pdf,
            config,
            self._pdf_text,
            prompt,
            self._messages[-12:],
            on_done=done,
            on_error=failed,
        )

    def _set_busy(self, busy: bool) -> None:
        self.summary_button.setEnabled(not busy)
        self.ask_button.setEnabled(not busy)
        self.question.setEnabled(not busy)
        self.model_combo.setEnabled(not busy)
        self.request_progress.setVisible(busy)



