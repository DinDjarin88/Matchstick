"""Colours and the application stylesheet (light and dark)."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QPalette

ACCENT = "#5654D6"  # Matchstick's indigo
ACCENT_DARK_MODE = "#8E8CF4"

LIGHT = {
    "window": "#F5F5F8", "surface": "#FFFFFF", "sidebar": "#ECECF2", "border": "#DADAE3",
    "text": "#1B1B23", "muted": "#62626F", "accent": ACCENT, "accent_text": "#FFFFFF",
    "accent_soft": "#E7E7FB", "hover": "#E2E2EC", "ok": "#1E7B4B", "ok_soft": "#DDF3E6",
    "warn": "#8A5A00", "warn_soft": "#FBEFD3", "bad": "#B3261E", "bad_soft": "#FADEDC",
    "input": "#FFFFFF",
}
DARK = {
    "window": "#17171C", "surface": "#212128", "sidebar": "#1C1C22", "border": "#34343F",
    "text": "#ECECF2", "muted": "#A0A0AE", "accent": ACCENT_DARK_MODE, "accent_text": "#14141A",
    "accent_soft": "#2C2C4A", "hover": "#2B2B35", "ok": "#6FD39B", "ok_soft": "#1D3A2A",
    "warn": "#F1C56A", "warn_soft": "#3D3219", "bad": "#F2948D", "bad_soft": "#472321",
    "input": "#1A1A20",
}


def is_dark() -> bool:
    try:
        return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    except AttributeError:  # Qt older than 6.5
        return QGuiApplication.palette().color(QPalette.Window).lightness() < 128


def colors(dark: bool | None = None) -> dict[str, str]:
    return DARK if (is_dark() if dark is None else dark) else LIGHT


def palette(c: dict[str, str]) -> QPalette:
    p = QPalette()
    p.setColor(QPalette.Window, QColor(c["window"]))
    p.setColor(QPalette.WindowText, QColor(c["text"]))
    p.setColor(QPalette.Base, QColor(c["input"]))
    p.setColor(QPalette.AlternateBase, QColor(c["surface"]))
    p.setColor(QPalette.Text, QColor(c["text"]))
    p.setColor(QPalette.Button, QColor(c["surface"]))
    p.setColor(QPalette.ButtonText, QColor(c["text"]))
    p.setColor(QPalette.ToolTipBase, QColor(c["surface"]))
    p.setColor(QPalette.ToolTipText, QColor(c["text"]))
    p.setColor(QPalette.Highlight, QColor(c["accent"]))
    p.setColor(QPalette.HighlightedText, QColor(c["accent_text"]))
    p.setColor(QPalette.PlaceholderText, QColor(c["muted"]))
    p.setColor(QPalette.Link, QColor(c["accent"]))
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        p.setColor(QPalette.Disabled, role, QColor(c["muted"]))
    return p


def stylesheet(c: dict[str, str]) -> str:
    arrow = (Path(__file__).with_name("arrow-dark.svg" if c is DARK else "arrow-light.svg")).as_posix()
    return f"""
* {{ font-size: 13px; }}
QMainWindow, QDialog {{ background: {c['window']}; }}
QLabel {{ color: {c['text']}; background: transparent; }}
QLabel[role="title"] {{ font-size: 22px; font-weight: 600; }}
QLabel[role="heading"] {{ font-size: 15px; font-weight: 600; }}
QLabel[role="section"] {{ font-size: 12px; font-weight: 600; color: {c['muted']}; }}
QLabel[role="muted"] {{ color: {c['muted']}; }}
QLabel[role="small"] {{ color: {c['muted']}; font-size: 12px; }}
QLabel[role="warn"] {{ color: {c['warn']}; }}
QLabel[role="bad"] {{ color: {c['bad']}; }}
QLabel[role="ok"] {{ color: {c['ok']}; }}

QLabel[badge="true"] {{ border-radius: 9px; padding: 2px 9px; font-size: 11px; font-weight: 600; }}
QLabel[kind="accent"] {{ background: {c['accent_soft']}; color: {c['accent']}; }}
QLabel[kind="ok"] {{ background: {c['ok_soft']}; color: {c['ok']}; }}
QLabel[kind="warn"] {{ background: {c['warn_soft']}; color: {c['warn']}; }}
QLabel[kind="bad"] {{ background: {c['bad_soft']}; color: {c['bad']}; }}
QLabel[kind="plain"] {{ background: {c['hover']}; color: {c['muted']}; }}

QFrame#sidebar {{ background: {c['sidebar']}; border: none; border-right: 1px solid {c['border']}; }}
QLabel#brand {{ font-size: 17px; font-weight: 700; padding: 4px 6px 0 6px; }}
QLabel#brandSub {{ color: {c['muted']}; font-size: 11px; padding: 0 6px 8px 6px; }}
QListWidget#nav {{ background: transparent; border: none; outline: none; }}
QListWidget#nav::item {{ padding: 9px 12px; border-radius: 7px; margin: 1px 0; color: {c['text']}; }}
QListWidget#nav::item:hover {{ background: {c['hover']}; }}
QListWidget#nav::item:selected {{ background: {c['accent']}; color: {c['accent_text']}; font-weight: 600; }}

QFrame#card {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 10px; }}
QFrame#banner {{ border-radius: 8px; background: {c['warn_soft']}; }}
QFrame#banner QLabel {{ color: {c['warn']}; }}
QFrame#activity {{ background: {c['surface']}; border: none; border-top: 1px solid {c['border']}; }}
QFrame#separator {{ background: {c['border']}; max-height: 1px; min-height: 1px; border: none; }}

QPushButton, QToolButton {{
    background: {c['surface']}; color: {c['text']}; border: 1px solid {c['border']};
    border-radius: 7px; padding: 6px 13px;
}}
QPushButton:hover, QToolButton:hover {{ background: {c['hover']}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {c['muted']}; background: {c['window']}; }}
QPushButton[primary="true"], QToolButton[primary="true"] {{
    background: {c['accent']}; color: {c['accent_text']}; border: 1px solid {c['accent']}; font-weight: 600;
}}
QPushButton[primary="true"]:hover, QToolButton[primary="true"]:hover {{ background: {c['accent']}; border-color: {c['text']}; }}
QPushButton[primary="true"]:disabled, QToolButton[primary="true"]:disabled {{
    background: {c['hover']}; color: {c['muted']}; border-color: {c['border']};
}}
QPushButton[danger="true"] {{ color: {c['bad']}; }}
QPushButton[flat="true"] {{ border: none; background: transparent; color: {c['accent']}; padding: 4px 6px; }}
QPushButton[flat="true"]:hover {{ background: {c['hover']}; }}
QToolButton {{ padding-right: 22px; }}
QToolButton::menu-button {{ border: none; width: 20px; border-top-right-radius: 7px; border-bottom-right-radius: 7px; }}
QToolButton::menu-arrow {{ width: 9px; height: 9px; }}
QToolButton::menu-indicator {{ subcontrol-origin: padding; subcontrol-position: right center; right: 8px; }}

QMenu {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 8px; padding: 5px; }}
QMenu::item {{ padding: 6px 22px 6px 12px; border-radius: 5px; color: {c['text']}; }}
QMenu::item:selected {{ background: {c['accent']}; color: {c['accent_text']}; }}
QMenu::item:disabled {{ color: {c['muted']}; }}
QMenu::separator {{ height: 1px; background: {c['border']}; margin: 4px 8px; }}

QLineEdit, QComboBox {{
    background: {c['input']}; color: {c['text']}; border: 1px solid {c['border']}; border-radius: 6px;
    padding: 5px 8px; selection-background-color: {c['accent']};
}}
QLineEdit:focus, QComboBox:focus {{ border-color: {c['accent']}; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: url("{arrow}"); width: 12px; height: 12px; }}
QComboBox QAbstractItemView {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {c['border']};
    selection-background-color: {c['accent']}; selection-color: {c['accent_text']}; }}
QCheckBox {{ color: {c['text']}; spacing: 7px; }}
QCheckBox:disabled {{ color: {c['muted']}; }}

QProgressBar {{ background: {c['hover']}; border: none; border-radius: 4px; max-height: 8px; min-height: 8px; }}
QProgressBar::chunk {{ background: {c['accent']}; border-radius: 4px; }}

QTreeWidget, QListWidget#log, QListWidget#checks {{
    background: {c['surface']}; color: {c['text']}; border: 1px solid {c['border']}; border-radius: 10px;
    outline: none; alternate-background-color: {c['surface']};
}}
QTreeWidget::item {{ padding: 7px 4px; border-bottom: 1px solid {c['border']}; }}
QTreeWidget::item:selected {{ background: {c['accent_soft']}; color: {c['text']}; }}
QListWidget#log::item, QListWidget#checks::item {{ padding: 6px 8px; border-bottom: 1px solid {c['border']}; }}
QHeaderView::section {{
    background: {c['surface']}; color: {c['muted']}; border: none; border-bottom: 1px solid {c['border']};
    padding: 7px 6px; font-size: 12px; font-weight: 600;
}}
QScrollArea {{ border: none; background: transparent; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {c['border']}; border-radius: 4px; min-height: 30px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QToolTip {{ background: {c['surface']}; color: {c['text']}; border: 1px solid {c['border']}; padding: 4px 6px; }}
"""
