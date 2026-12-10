"""Look and feel: colours, fonts, Windows 11 icons (Segoe Fluent Icons) and a
dark title bar. Everything is drawn in code, so there are no image files."""
from __future__ import annotations

import sys

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QIcon, QPainter, QPalette, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

# ---------------------------------------------------------------- palette
ACCENT = "#5b8cff"
ACCENT_HOVER = "#729cff"
ACCENT_SOFT = "#22304d"
BG = "#0f1115"
SIDEBAR = "#14171c"
PANEL = "#181b21"
PANEL2 = "#1f232b"
PANEL3 = "#272c36"
BORDER = "#2a2f39"
TEXT = "#e8eaee"
MUTED = "#8c93a0"
DANGER = "#f2555a"
OK = "#3ecf8e"
WARN = "#f5a524"

CATEGORY_COLOURS = {
    "person": "#f08a4b",
    "vehicle": "#a77bff",
    "motion": "#5b8cff",
    "sound": "#2fbfb3",
    "doorbell": "#f2555a",
    "other": "#8c93a0",
}

# ---------------------------------------------------------------- icons
# Segoe Fluent Icons (Windows 11) / Segoe MDL2 Assets (Windows 10) code points
GLYPHS = {
    "live": "", "events": "", "cloud": "", "settings": "",
    "play": "", "stop": "", "pause": "", "volume": "", "mute": "",
    "popout": "", "more": "", "refresh": "", "home": "",
    "away": "", "snooze": "", "bell": "", "download": "", "folder": "",
    "save": "", "calendar": "", "camera": "", "battery": "",
    "lan": "", "fullscreen": "", "close": "", "check": "",
    "picture": "", "lock": "", "grid": "", "single": "",
    "chevron_left": "", "chevron_right": "", "warning": "", "info": "",
    "person": "", "car": "", "motion": "", "sound": "",
    "doorbell": "", "other": "", "startall": "", "stopall": "",
    "down": "", "pip": "",
}
_FALLBACK = {
    "live": "▦", "events": "◷", "cloud": "☁", "settings": "⚙", "play": "▶", "stop": "■",
    "pause": "❚❚", "volume": "🔊", "mute": "🔇", "popout": "⧉", "more": "⋯", "refresh": "⟳",
    "home": "⌂", "away": "✈", "snooze": "☾", "bell": "🔔", "download": "⤓", "folder": "📁",
    "save": "💾", "calendar": "📅", "camera": "📷", "battery": "🔋", "lan": "⇄",
    "fullscreen": "⛶", "close": "✕", "check": "✓", "picture": "🖼", "lock": "🔒",
    "grid": "▦", "single": "□", "chevron_left": "‹", "chevron_right": "›", "warning": "⚠",
    "info": "ⓘ", "person": "👤", "car": "🚗", "motion": "〰", "sound": "🔊", "doorbell": "🔔",
    "other": "•", "startall": "▶", "stopall": "■", "down": "▾", "pip": "⧉",
}
_icon_family: str | None = None
_ui_family = "Segoe UI"


def _families() -> set[str]:
    try:
        return set(QFontDatabase.families())
    except Exception:
        return set()


def icon_family() -> str | None:
    global _icon_family
    if _icon_family is None:
        fams = _families()
        _icon_family = next((f for f in ("Segoe Fluent Icons", "Segoe MDL2 Assets") if f in fams), "")
    return _icon_family or None


def glyph(name: str) -> str:
    return GLYPHS.get(name, "") if icon_family() else _FALLBACK.get(name, "")


def icon_font(px: int = 14) -> QFont:
    f = QFont(icon_family() or _ui_family)
    f.setPixelSize(px)
    return f


def icon(name: str, colour: str = TEXT, px: int = 16) -> QIcon:
    """A crisp icon rendered from the Windows icon font."""
    ic = QIcon()
    for scale in (1, 2):
        size = px * scale
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        f = icon_font(int(size * 0.92))
        p.setFont(f)
        p.setPen(QColor(colour))
        p.drawText(QRectF(0, 0, size, size), Qt.AlignCenter, glyph(name))
        p.end()
        pm.setDevicePixelRatio(scale)
        ic.addPixmap(pm)
    return ic


def icon_button(name: str, tip: str = "", size: int = 32, px: int = 15, colour: str = TEXT,
                checkable: bool = False, obj: str = "iconbtn") -> QPushButton:
    b = QPushButton()
    b.setObjectName(obj)
    b.setIcon(icon(name, colour, px))
    b.setIconSize(QSize(px, px))
    b.setFixedSize(size, size)
    b.setToolTip(tip)
    b.setCursor(Qt.PointingHandCursor)
    b.setCheckable(checkable)
    return b


def text_button(name: str, text: str, tip: str = "", height: int = 30, px: int = 13,
                colour: str = TEXT, obj: str = "labelbtn") -> QPushButton:
    """A button with an icon and a word or two, so it's obvious what it does."""
    b = QPushButton(text)
    b.setObjectName(obj)
    b.setIcon(icon(name, colour, px))
    b.setIconSize(QSize(px, px))
    b.setFixedHeight(height)
    b.setToolTip(tip or text)
    b.setCursor(Qt.PointingHandCursor)
    b.setProperty("full_text", text)
    return b


def set_button(button: QPushButton, name: str, text: str, colour: str = TEXT, px: int = 13) -> None:
    """Change a labelled button's icon and words together."""
    set_icon(button, name, colour, px)
    button.setProperty("full_text", text)
    if button.text():
        button.setText(text)
    button.setToolTip(text)


def set_compact(button: QPushButton, compact: bool) -> None:
    """Icon only (when space is short) or icon and words."""
    button.setText("" if compact else (button.property("full_text") or ""))


def set_icon(button: QPushButton, name: str, colour: str = TEXT, px: int = 15) -> None:
    button.setIcon(icon(name, colour, px))
    button.setIconSize(QSize(px, px))


# ---------------------------------------------------------------- stylesheet
def _style() -> str:
    ui = _ui_family
    return f"""
* {{ font-family: '{ui}'; font-size: 10pt; color: {TEXT}; outline: none; }}
QMainWindow, QDialog {{ background: {BG}; }}
QWidget#page {{ background: {BG}; }}
QWidget#sidebar {{ background: {SIDEBAR}; border-right: 1px solid {BORDER}; }}
QLabel {{ background: transparent; }}
QLabel#h1 {{ font-size: 18pt; font-weight: 600; }}
QLabel#h2 {{ font-size: 12pt; font-weight: 600; }}
QLabel#sub, QLabel#muted {{ color: {MUTED}; }}
QLabel#brand {{ font-size: 14pt; font-weight: 700; }}

QFrame#card {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; }}
QFrame#statuscard {{ background: {PANEL2}; border: 1px solid {BORDER}; border-radius: 10px; }}

QPushButton {{ background: {PANEL2}; border: 1px solid {BORDER}; border-radius: 8px; padding: 7px 14px; }}
QPushButton:hover {{ background: {PANEL3}; }}
QPushButton:pressed {{ background: {PANEL}; }}
QPushButton:disabled {{ color: #5a606b; }}
QPushButton:checked {{ background: {ACCENT_SOFT}; border-color: {ACCENT}; color: white; }}
QPushButton#primary {{ background: {ACCENT}; border: 1px solid {ACCENT}; color: white; font-weight: 600; }}
QPushButton#primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#primary:disabled {{ background: {ACCENT_SOFT}; border-color: {ACCENT_SOFT}; color: #a9b8d8; }}
QPushButton#ghost {{ background: transparent; border: 1px solid transparent; }}
QPushButton#ghost:hover {{ background: {PANEL2}; }}
QPushButton#iconbtn {{ background: transparent; border: none; border-radius: 8px; padding: 0; }}
QPushButton#iconbtn:hover {{ background: rgba(255,255,255,0.08); }}
QPushButton#iconbtn:checked {{ background: {ACCENT_SOFT}; }}
QPushButton#iconbtn::menu-indicator {{ image: none; width: 0; }}
QPushButton#labelbtn {{ background: rgba(255,255,255,0.05); border: 1px solid {BORDER}; border-radius: 8px;
    padding: 0 10px; font-size: 9pt; }}
QPushButton#labelbtn:hover {{ background: rgba(255,255,255,0.10); border-color: #3a4150; }}
QPushButton#labelbtn:pressed {{ background: {ACCENT_SOFT}; }}
QPushButton#labelbtn:disabled {{ color: {MUTED}; }}
QPushButton#labelbtn::menu-indicator {{ image: none; width: 0; }}
QPushButton#nav {{ background: transparent; border: none; text-align: left; padding: 9px 12px; border-radius: 8px;
                   font-size: 10.5pt; color: {MUTED}; }}
QPushButton#nav:hover {{ background: {PANEL2}; color: {TEXT}; }}
QPushButton#nav:checked {{ background: {ACCENT_SOFT}; color: white; font-weight: 600; }}
QPushButton#seg {{ background: transparent; border: none; border-radius: 6px; padding: 5px 12px; color: {MUTED}; }}
QPushButton#seg:hover {{ color: {TEXT}; }}
QPushButton#seg:checked {{ background: {PANEL3}; color: white; font-weight: 600; }}
QFrame#segbar {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 9px; }}
QPushButton#chip {{ border-radius: 14px; padding: 5px 12px; font-size: 9pt; background: {PANEL}; color: {MUTED}; }}
QPushButton#chip:hover {{ color: {TEXT}; }}
QPushButton#chip:checked {{ color: white; }}

QLineEdit, QComboBox, QSpinBox, QTimeEdit, QDateEdit {{ background: {PANEL2}; border: 1px solid {BORDER};
    border-radius: 8px; padding: 6px 10px; min-height: 20px; selection-background-color: {ACCENT}; }}
QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QTimeEdit:focus, QDateEdit:focus {{ border-color: {ACCENT}; }}
QComboBox::drop-down, QDateEdit::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {PANEL2}; border: 1px solid {BORDER}; selection-background-color: {ACCENT_SOFT}; padding: 4px; }}
QSpinBox::up-button, QSpinBox::down-button, QTimeEdit::up-button, QTimeEdit::down-button {{ width: 16px; border: none; }}
QCalendarWidget QWidget {{ alternate-background-color: {PANEL2}; }}
QCalendarWidget QToolButton {{ background: transparent; border: none; padding: 4px 8px; }}
QCalendarWidget QAbstractItemView {{ background: {PANEL}; selection-background-color: {ACCENT}; }}

QListWidget {{ background: transparent; border: none; }}
QListWidget::item {{ border: none; border-radius: 10px; margin: 2px 0; }}
QListWidget::item:selected {{ background: {ACCENT_SOFT}; }}
QListWidget::item:hover:!selected {{ background: {PANEL2}; }}
QListWidget#plain {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 10px; padding: 4px; }}
QListWidget#plain::item {{ padding: 8px 10px; }}

QScrollArea {{ background: transparent; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #343a46; border-radius: 4px; min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: #46505f; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #343a46; border-radius: 4px; min-width: 32px; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ width: 0; height: 0; background: none; }}

QSlider::groove:horizontal {{ height: 4px; background: {PANEL3}; border-radius: 2px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 2px; }}
QSlider::handle:horizontal {{ background: white; width: 14px; height: 14px; margin: -5px 0; border-radius: 7px; }}

QTabWidget::pane {{ border: none; top: -1px; }}
QTabBar::tab {{ background: transparent; color: {MUTED}; padding: 9px 16px; border-bottom: 2px solid transparent; font-size: 10.5pt; }}
QTabBar::tab:hover {{ color: {TEXT}; }}
QTabBar::tab:selected {{ color: white; border-bottom: 2px solid {ACCENT}; font-weight: 600; }}

QGroupBox {{ background: {PANEL}; border: 1px solid {BORDER}; border-radius: 12px; margin-top: 30px; padding: 16px 14px 12px 14px; }}
QGroupBox::title {{ subcontrol-origin: margin; subcontrol-position: top left; left: 4px; top: 4px;
                    padding: 0 4px; color: {TEXT}; font-weight: 600; font-size: 10.5pt; }}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 5px; border: 1px solid #4a5160; background: {PANEL2}; }}
QCheckBox::indicator:hover {{ border-color: {ACCENT}; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: none; }}

QSplitter::handle {{ background: transparent; width: 12px; }}
QStatusBar {{ background: {SIDEBAR}; color: {MUTED}; border-top: 1px solid {BORDER}; }}
QStatusBar::item {{ border: none; }}
QToolTip {{ background: {PANEL3}; color: {TEXT}; border: 1px solid {BORDER}; padding: 5px 8px; border-radius: 6px; }}
QMenu {{ background: {PANEL2}; border: 1px solid {BORDER}; border-radius: 10px; padding: 6px; }}
QMenu::item {{ padding: 7px 26px 7px 12px; border-radius: 6px; }}
QMenu::item:selected {{ background: {ACCENT_SOFT}; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 5px 8px; }}
QMessageBox, QInputDialog {{ background: {PANEL}; }}
"""


def apply(app: QApplication) -> None:
    global _ui_family
    fams = _families()
    _ui_family = next((f for f in ("Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI", "Inter")
                       if f in fams), app.font().family())
    app.setStyle("Fusion")
    f = QFont(_ui_family)
    f.setPointSizeF(10)
    app.setFont(f)
    pal = QPalette()
    for role, col in ((QPalette.Window, BG), (QPalette.Base, PANEL), (QPalette.AlternateBase, PANEL2),
                      (QPalette.Text, TEXT), (QPalette.WindowText, TEXT), (QPalette.Button, PANEL2),
                      (QPalette.ButtonText, TEXT), (QPalette.Highlight, ACCENT),
                      (QPalette.HighlightedText, "#ffffff"), (QPalette.ToolTipBase, PANEL3),
                      (QPalette.ToolTipText, TEXT), (QPalette.PlaceholderText, "#6b7280")):
        pal.setColor(role, QColor(col))
    app.setPalette(pal)
    app.setStyleSheet(_style())


def dark_titlebar(w: QWidget) -> None:
    """Dark window title bar on Windows 10/11 (and rounded corners on 11)."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        hwnd = int(w.winId())
        val = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (new, old)
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                break
        colour = ctypes.c_int(0x00151714)  # caption colour (BGR) to match the sidebar
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(colour), ctypes.sizeof(colour))
    except Exception:
        pass


def pill(text: str, bg: str, fg: str = "white") -> str:
    """Stylesheet for a small rounded label."""
    return (f"background: {bg}; color: {fg}; border-radius: 9px; padding: 2px 9px; "
            f"font-size: 8.5pt; font-weight: 600;")


def app_icon(alert: bool = False) -> QIcon:
    """A camera-lens app icon, drawn so there are no image files to ship."""
    ic = QIcon()
    for size in (16, 24, 32, 48, 64, 128, 256):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        s = size
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(ACCENT))
        p.drawRoundedRect(QRectF(s * 0.04, s * 0.04, s * 0.92, s * 0.92), s * 0.26, s * 0.26)
        p.setBrush(QColor("#0b1630"))
        p.drawEllipse(QRectF(s * 0.22, s * 0.22, s * 0.56, s * 0.56))
        p.setBrush(QColor("#9fbcff"))
        p.drawEllipse(QRectF(s * 0.36, s * 0.36, s * 0.28, s * 0.28))
        p.setBrush(QColor("white"))
        p.drawEllipse(QRectF(s * 0.40, s * 0.38, s * 0.09, s * 0.09))
        if alert:
            p.setBrush(QColor(DANGER))
            p.setPen(QPen(QColor(BG), max(1, s * 0.05)))
            p.drawEllipse(QRectF(s * 0.6, s * 0.0, s * 0.4, s * 0.4))
        p.end()
        ic.addPixmap(pm)
    return ic


def segmented(options: list[tuple[str, str]], current: str, on_change) -> tuple[QWidget, dict]:
    """A segmented control (like Windows 11's). options: [(key, label)]."""
    from PySide6.QtWidgets import QButtonGroup, QFrame, QHBoxLayout
    bar = QFrame()
    bar.setObjectName("segbar")
    lay = QHBoxLayout(bar)
    lay.setContentsMargins(3, 3, 3, 3)
    lay.setSpacing(2)
    group = QButtonGroup(bar)
    group.setExclusive(True)
    btns = {}
    for key, label in options:
        b = QPushButton(label)
        b.setObjectName("seg")
        b.setCheckable(True)
        b.setCursor(Qt.PointingHandCursor)
        b.setChecked(key == current)
        b.clicked.connect(lambda _=False, k=key: on_change(k))
        group.addButton(b)
        lay.addWidget(b)
        btns[key] = b
    bar._group = group  # keep a reference
    return bar, btns


class DatePicker(QPushButton):
    """A date button that opens a calendar when clicked anywhere on it.
    Mirrors the bits of QDateEdit HomeCam uses (date/setDate/dateChanged/...)."""
    from PySide6.QtCore import Signal as _Signal
    dateChanged = _Signal(object)

    def __init__(self, date=None, parent=None):
        from PySide6.QtCore import QDate
        from PySide6.QtWidgets import QCalendarWidget, QMenu, QWidgetAction
        super().__init__(parent)
        self._date = date or QDate.currentDate()
        self._max = None
        self._fmt = "ddd d MMM yyyy"
        self.setCursor(Qt.PointingHandCursor)
        self.setIcon(icon("calendar", TEXT, 14))
        self.setIconSize(QSize(14, 14))
        self.setMinimumWidth(170)
        self.setToolTip("Pick a day")
        self._menu = QMenu(self)
        self._cal = QCalendarWidget()
        self._cal.setGridVisible(False)
        self._cal.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        self._cal.clicked.connect(self._picked)
        self._cal.activated.connect(self._picked)
        act = QWidgetAction(self._menu)
        act.setDefaultWidget(self._cal)
        self._menu.addAction(act)
        self.clicked.connect(self._open)
        self._refresh()

    def _open(self) -> None:
        self._cal.setSelectedDate(self._date)
        if self._max is not None:
            self._cal.setMaximumDate(self._max)
        self._menu.popup(self.mapToGlobal(self.rect().bottomLeft()))

    def _picked(self, d) -> None:
        self._menu.hide()
        self.setDate(d)

    def _refresh(self) -> None:
        self.setText("  " + self._date.toString(self._fmt))

    # QDateEdit-compatible bits
    def date(self):
        return self._date

    def setDate(self, d) -> None:
        if self._max is not None and d > self._max:
            d = self._max
        if d == self._date:
            return
        self._date = d
        self._refresh()
        self.dateChanged.emit(d)

    def setMaximumDate(self, d) -> None:
        self._max = d

    def maximumDate(self):
        return self._max

    def setDisplayFormat(self, fmt: str) -> None:
        self._fmt = fmt
        self._refresh()

    def setCalendarPopup(self, _on: bool) -> None:
        pass
