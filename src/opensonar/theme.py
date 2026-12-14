"""opensonar's look ("Abyss"): deep blue-green surfaces, a teal accent, amber for measurements and coral
for recording. Only the screen changes; the data never does."""

# surfaces, from the deepest (sonar view) to the lightest (inputs)
DEEP = "#060e14"
BASE = "#0b1620"
SURFACE = "#112230"
RAISED = "#18303f"
BORDER = "#25445a"
# text
TEXT = "#e2eef2"
MUTED = "#8fa9b6"
DISABLED = "#4d6676"
# accents
ACCENT = "#2ec4b6"         # teal: primary actions, selection, sliders
ACCENT_DARK = "#1a8f86"
WATER = "#4da8da"          # blue: range rings and bearing lines
AMBER = "#f4b942"          # ruler, marks
CORAL = "#ff6b6b"          # recording, stop, lost pings
WARN = "#f29e4c"


def rgb(hex_color):
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


QSS = f"""
* {{ color: {TEXT}; font-size: 10pt; }}
QMainWindow, QDialog {{ background: {BASE}; }}
QDockWidget {{ titlebar-close-icon: none; }}
QDockWidget::title {{ background: {BASE}; padding: 8px 10px; color: {MUTED};
                      font-weight: bold; letter-spacing: 1px; }}
QScrollArea, QScrollArea > QWidget > QWidget {{ background: {BASE}; border: none; }}

QGroupBox {{ background: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px;
             margin-top: 12px; padding: 10px 6px 6px 6px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; color: {ACCENT};
                    font-weight: bold; }}

QPushButton {{ background: {RAISED}; border: 1px solid {BORDER}; border-radius: 7px; padding: 6px 12px; }}
QPushButton:hover {{ border-color: {ACCENT}; }}
QPushButton:pressed, QPushButton:checked {{ background: {ACCENT_DARK}; border-color: {ACCENT}; }}
QPushButton:disabled {{ color: {DISABLED}; background: {SURFACE}; border-color: {SURFACE}; }}
QPushButton[role="primary"] {{ background: {ACCENT}; color: {DEEP}; border-color: {ACCENT}; font-weight: bold; }}
QPushButton[role="primary"]:hover {{ background: #4fd8cb; }}
QPushButton[role="primary"]:disabled {{ background: {RAISED}; color: {DISABLED}; border-color: {BORDER}; }}
QPushButton[role="danger"] {{ color: {CORAL}; border-color: {CORAL}; }}
QPushButton[role="danger"]:hover {{ background: #3a1e26; }}
QPushButton[role="danger"]:disabled {{ color: {DISABLED}; border-color: {SURFACE}; }}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{ background: {DEEP}; border: 1px solid {BORDER};
    border-radius: 6px; padding: 2px 4px; min-height: 20px; selection-background-color: {ACCENT}; selection-color: {DEEP}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{ border-color: {ACCENT}; }}
QLineEdit:disabled, QSpinBox:disabled, QDoubleSpinBox:disabled, QComboBox:disabled {{ color: {DISABLED}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox::down-arrow, QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{ image: url(@DOWN@); width: 10px; height: 10px; }}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{ image: url(@UP@); width: 10px; height: 10px; }}
QSpinBox::up-button, QDoubleSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::down-button {{
    border: none; width: 16px; }}
QComboBox QAbstractItemView {{ background: {SURFACE}; border: 1px solid {BORDER};
    selection-background-color: {ACCENT}; selection-color: {DEEP}; }}

QListWidget, QTableWidget {{ background: {DEEP}; border: 1px solid {BORDER}; border-radius: 6px;
    gridline-color: {BORDER}; selection-background-color: {ACCENT_DARK}; }}
QHeaderView::section {{ background: {RAISED}; color: {MUTED}; border: none; padding: 4px; }}

QCheckBox::indicator {{ width: 15px; height: 15px; border: 1px solid {BORDER}; border-radius: 4px;
                        background: {DEEP}; }}
QCheckBox::indicator:checked, QListWidget::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; }}

QSlider::groove:horizontal {{ height: 4px; background: {RAISED}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: {TEXT}; border: 2px solid {ACCENT}; width: 12px; height: 12px;
                              margin: -6px 0; border-radius: 8px; }}
QSlider::groove:horizontal:disabled, QSlider::sub-page:horizontal:disabled {{ background: {RAISED}; }}
QSlider::handle:horizontal:disabled {{ border-color: {DISABLED}; background: {DISABLED}; }}

QToolBar {{ background: {BASE}; border: none; border-bottom: 1px solid {BORDER}; padding: 4px; spacing: 4px; }}
QToolButton {{ background: transparent; border: 1px solid transparent; border-radius: 7px; padding: 5px 10px; }}
QToolButton:hover {{ background: {RAISED}; border-color: {BORDER}; }}
QToolButton:checked {{ background: {ACCENT_DARK}; border-color: {ACCENT}; }}
QToolButton#record:checked {{ background: #4a1f27; border-color: {CORAL}; color: {CORAL}; }}
QToolBar::separator {{ background: {BORDER}; width: 1px; margin: 4px 6px; }}

QStatusBar {{ background: {DEEP}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
QStatusBar QLabel {{ color: {MUTED}; padding: 0 6px; }}
QToolTip {{ background: {RAISED}; color: {TEXT}; border: 1px solid {ACCENT}; padding: 4px; }}
QScrollBar:vertical {{ background: {BASE}; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: {BORDER}; border-radius: 5px; min-height: 24px; }}
QScrollBar:horizontal {{ background: {BASE}; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: {BORDER}; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QSplitter::handle, QMainWindow::separator {{ background: {BORDER}; width: 1px; }}
QProgressBar {{ background: {DEEP}; border: 1px solid {BORDER}; border-radius: 6px; text-align: center; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}
"""


def apply(app):
    """Fusion style, the Abyss palette (for widgets the style sheet does not reach) and the style sheet."""
    from PySide6 import QtGui, QtWidgets
    app.setStyle(QtWidgets.QStyleFactory.create("Fusion"))
    p = QtGui.QPalette()
    R, C = QtGui.QPalette.ColorRole, QtGui.QColor
    for role, colour in ((R.Window, BASE), (R.WindowText, TEXT), (R.Base, DEEP), (R.AlternateBase, SURFACE),
                         (R.Text, TEXT), (R.Button, RAISED), (R.ButtonText, TEXT), (R.Highlight, ACCENT),
                         (R.HighlightedText, DEEP), (R.ToolTipBase, RAISED), (R.ToolTipText, TEXT),
                         (R.PlaceholderText, DISABLED), (R.Link, ACCENT)):
        p.setColor(role, C(colour))
    for role in (R.WindowText, R.Text, R.ButtonText):
        p.setColor(QtGui.QPalette.ColorGroup.Disabled, role, C(DISABLED))
    app.setPalette(p)
    app.setStyleSheet(QSS.replace("@DOWN@", _arrow("down")).replace("@UP@", _arrow("up")))


def _arrow(direction):
    """Path of a small teal arrow (SVG, in the user cache): style sheets take images only from files."""
    import os
    import tempfile
    folder = os.path.join(tempfile.gettempdir(), f"opensonar-theme-{os.getuid() if hasattr(os, 'getuid') else 0}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{direction}.svg")
    points = "1,3 5,8 9,3" if direction == "down" else "1,7 5,2 9,7"
    with open(path, "w") as f:
        f.write(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><polyline points="{points}" '
                f'fill="none" stroke="{ACCENT}" stroke-width="1.8" stroke-linecap="round"/></svg>')
    return path.replace(os.sep, "/")


def set_role(button, role):
    """role: "primary" (filled teal) or "danger" (coral outline)."""
    button.setProperty("role", role)
    button.style().unpolish(button)
    button.style().polish(button)
