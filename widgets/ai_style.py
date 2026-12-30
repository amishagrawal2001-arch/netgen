"""How the windows of Netgen AI look, on a dark desktop too."""
from PyQt5.QtGui import QColor, QPalette
from PyQt5.QtWidgets import (
    QAbstractButton, QAbstractSpinBox, QApplication, QComboBox, QLineEdit, QPushButton, QWidget,
)

NAME = "netgenAi"       # the object name of the window that has the STYLE
STYLE = """
QWidget#netgenAi, QWidget#netgenAi QDialog { background: #f4f6f9; color: #1f2933; }
QLabel, QComboBox, QSpinBox, QCheckBox, QRadioButton, QGroupBox { font-size: 13px; }
QLabel, QCheckBox, QRadioButton, QGroupBox { color: #1f2933; }
QCheckBox:disabled, QRadioButton:disabled, QGroupBox:disabled, QLabel:disabled { color: #a3acba; }
QLineEdit, QPlainTextEdit, QTextBrowser {
    background: #ffffff; border: 1px solid #d0d6df; border-radius: 6px; padding: 5px 8px; font-size: 13px;
    color: #1f2933; }
QComboBox QLineEdit { border: none; padding: 0 2px; }
QLineEdit:focus, QPlainTextEdit:focus { border: 1px solid #2563eb; }
QComboBox QLineEdit:focus { border: none; }
QLineEdit:disabled { background: #eef1f5; color: #8a94a5; }
QPushButton { background: #2563eb; color: #ffffff; border: 1px solid #1d4ed8; border-radius: 6px; padding: 5px 14px;
    font-size: 13px; font-weight: 600; min-height: 18px; }
QPushButton:hover { background: #1d4ed8; }
QPushButton:pressed { background: #153e9f; }
QPushButton:disabled { background: #dfe4eb; color: #8a94a5; border-color: #dfe4eb; }
QPushButton[quiet="true"] { background: #ffffff; color: #1f2933; border: 1px solid #d0d6df; font-weight: 500; }
QPushButton[quiet="true"]:hover { background: #eef2f8; }
QPushButton[quiet="true"]:disabled { color: #a3acba; background: #f4f6f9; }
QPushButton[menu="true"] { padding-right: 26px; }
QPushButton::menu-indicator { subcontrol-origin: padding; subcontrol-position: right center; right: 8px; }
QTabWidget::pane { border: 1px solid #d0d6df; border-radius: 6px; background: #ffffff; top: -1px; }
QTabBar::tab { background: #e9edf3; color: #5a6472; border: 1px solid #d0d6df; border-bottom: none; padding: 6px 11px;
    margin-right: 2px; border-top-left-radius: 6px; border-top-right-radius: 6px; font-size: 12px; font-weight: 600; }
QTabBar::tab:selected { background: #ffffff; color: #2563eb; }
QTabBar::tab:hover:!selected { background: #ffffff; color: #1f2933; }
QSplitter::handle { background: transparent; height: 6px; }
"""


def light_fields(window: QWidget) -> None:
    """STYLE leaves drop-down lists, numbers and check marks to the system,
    which draws them dark on a dark desktop. For the window of Netgen AI, and
    for those that belong to it; others stay as they are."""
    above = window
    while above is not None and above.objectName() != NAME:
        above = above.parentWidget()
    if above is None:
        return
    style, palette = QApplication.style(), QPalette()
    if style.objectName() != "macintosh":       # a Mac's have a text of their own
        for group in (QPalette.Active, QPalette.Inactive, QPalette.Disabled):
            for role in range(QPalette.NColorRoles):
                palette.setBrush(group, role, style.standardPalette().brush(group, role))
        for kind in (QComboBox, QAbstractSpinBox, QAbstractButton):
            for field in window.findChildren(kind):
                if not isinstance(field, QPushButton):
                    for part in (field, *field.findChildren(QLineEdit)):
                        part.setPalette(palette)
    palette = window.palette()      # by this the lists of checks choose their colours
    palette.setColor(QPalette.Window, QColor("#f4f6f9"))
    palette.setColor(QPalette.WindowText, QColor("#1f2933"))
    window.setPalette(palette)
