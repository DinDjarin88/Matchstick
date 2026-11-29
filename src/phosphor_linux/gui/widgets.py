"""Small building blocks shared by the pages."""

from __future__ import annotations

import datetime as dt
from typing import Optional

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget


def repolish(widget: QWidget) -> None:
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def set_prop(widget: QWidget, name: str, value: object) -> None:
    if widget.property(name) != value:
        widget.setProperty(name, value)
        repolish(widget)


def label(text: str = "", role: Optional[str] = None, wrap: bool = False, selectable: bool = False) -> QLabel:
    widget = QLabel(text)
    if role:
        widget.setProperty("role", role)
    widget.setWordWrap(wrap)
    if selectable:
        widget.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return widget


def badge(text: str, kind: str = "plain") -> QLabel:
    widget = QLabel(text)
    widget.setProperty("badge", True)
    widget.setProperty("kind", kind)
    widget.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
    return widget


def button(text: str, primary: bool = False, danger: bool = False, flat: bool = False) -> QPushButton:
    widget = QPushButton(text)
    if primary:
        widget.setProperty("primary", True)
    if danger:
        widget.setProperty("danger", True)
    if flat:
        widget.setProperty("flat", True)
    widget.setCursor(Qt.PointingHandCursor)
    return widget


def separator() -> QFrame:
    line = QFrame()
    line.setObjectName("separator")
    line.setFixedHeight(1)
    return line


def card() -> tuple[QFrame, QVBoxLayout]:
    frame = QFrame()
    frame.setObjectName("card")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(18, 16, 18, 16)
    layout.setSpacing(8)
    return frame, layout


class Banner(QFrame):
    """A soft warning strip that hides itself when it has nothing to say."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("banner")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        self._label = QLabel()
        self._label.setWordWrap(True)
        layout.addWidget(self._label)
        self.hide()

    def show_text(self, text: str) -> None:
        self._label.setText(text)
        self.setVisible(bool(text))


def clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        elif item.layout() is not None:
            clear_layout(item.layout())


def relative_time(when: Optional[dt.datetime], now: Optional[dt.datetime] = None) -> str:
    """'5 minutes ago', 'in 3 hours', 'yesterday', or a date for anything further off."""
    if when is None:
        return "never"
    now = now or dt.datetime.now().astimezone()
    when = when.astimezone()
    seconds = (now - when).total_seconds()
    future = seconds < 0
    seconds = abs(seconds)

    def phrase(amount: int, unit: str) -> str:
        text = f"{amount} {unit}{'' if amount == 1 else 's'}"
        return f"in {text}" if future else f"{text} ago"

    if seconds < 60:
        return "in under a minute" if future else "just now"
    if seconds < 3600:
        return phrase(int(seconds // 60), "minute")
    if seconds < 86400:
        return phrase(int(seconds // 3600), "hour")
    days = abs((now.date() - when.date()).days)
    if days == 1:
        return "tomorrow" if future else "yesterday"
    if days < 7:
        return phrase(days, "day")
    return when.strftime("%d %b %Y")


def clock_time(when: Optional[dt.datetime]) -> str:
    """A date and time for the near future or past: 'today 21:30', 'Tue 21:30', '14 Mar 21:30'."""
    if when is None:
        return "–"
    when = when.astimezone()
    today = dt.datetime.now().astimezone().date()
    delta = (when.date() - today).days
    if delta == 0:
        day = "today"
    elif delta == 1:
        day = "tomorrow"
    elif delta == -1:
        day = "yesterday"
    elif 0 < delta < 7:
        day = when.strftime("%a")
    else:
        day = when.strftime("%d %b")
    return f"{day} {when.strftime('%H:%M')}"
