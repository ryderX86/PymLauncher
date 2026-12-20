"""
QLineEdit subclass that allows ctrl+click-able file path links

Completely unnecessary but a nice QoL thing, IMO
"""

from typing import Sequence, cast
import os

from PySide6.QtCore import QEvent, QObject, Qt, QUrl
from PySide6.QtGui import (
    QDesktopServices,
    QEnterEvent,
    QFont,
    QMouseEvent,
)
from PySide6.QtWidgets import QApplication, QLineEdit, QToolButton

from launcher.functions import is_path_valid


class FilePathLineEdit(QLineEdit):
    """
    QLineEdit but you can ctrl+click file path links to open it in explorer.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._font = self.font()
        self._regen_underline_font()
        self._underline_shown = False
        self._link_valid = is_path_valid(self.text())
        self.textEdited.connect(self._on_text_change)
        self._font_manually_changed = False

    def _on_text_change(self, new_text: str):
        self._link_valid = is_path_valid(new_text)

    def _regen_underline_font(self):
        ulf = QFont(self._font)
        ulf.setUnderline(True)
        self._underline_font = ulf

    def setText(self, arg__1: str | None) -> None:
        super().setText(arg__1)
        self._on_text_change(arg__1 or "")

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.FontChange
            and not self._font_manually_changed
        ):
            self._font = self.font()
            self._regen_underline_font()
            self._set_underline(self._underline_shown)

    def setFont(self, arg__1: QFont | str | Sequence[str]) -> None:
        self._font_manually_changed = True
        super().setFont(arg__1)
        self._font_manually_changed = False

    def _ctrl_mod_active(self):
        return bool(
            QApplication.queryKeyboardModifiers()
            & Qt.KeyboardModifier.ControlModifier
        )

    def _try_open_link(self):
        """
        Checks if the file exists, and opens it. Does not test for ctrl+clicks.
        """
        if not (self._link_valid and os.path.exists(self.text())):
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(self.text()))

    def event(self, arg__1: QEvent) -> bool:
        match arg__1.type():
            case QEvent.Type.MouseButtonPress if (
                self._ctrl_mod_active() and not self.isEnabled()
            ):
                # mousePressEvent won't trigger if `setDisabled(True)` was run,
                # so we'd need to trigger _try_open_link from here.
                self._try_open_link()
        return super().event(arg__1)

    def mousePressEvent(self, arg__1: QMouseEvent) -> None:
        if self._ctrl_mod_active():
            self._try_open_link()
        else:
            super().mousePressEvent(arg__1)

    def _set_underline(self, shown: bool):
        self._underline_shown = shown
        if self._underline_shown:
            self.setFont(self._underline_font)
            for child in self.findChildren(QToolButton):
                new_font = QFont(self._font)
                new_font.setUnderline(False)
                child.setFont(new_font)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setFont(self._font)
            if self.underMouse():
                self.setCursor(Qt.CursorShape.IBeamCursor)
            else:
                self.unsetCursor()

    def enterEvent(self, event: QEnterEvent) -> None:
        super().enterEvent(event)
        if win := self.window():
            win.installEventFilter(self)
        if self._link_valid and self._ctrl_mod_active():
            self._set_underline(True)
        else:
            self._set_underline(False)

    def leaveEvent(self, event: QEvent) -> None:
        super().leaveEvent(event)
        if self._underline_shown:
            self._set_underline(False)
        if win := self.window():
            win.removeEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            event.type() in {QEvent.Type.KeyPress, QEvent.Type.KeyRelease}
            and self._link_valid
        ):
            self._set_underline(self._ctrl_mod_active())

        return super().eventFilter(watched, event)
