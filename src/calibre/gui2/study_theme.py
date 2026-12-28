"""Vintage study appearance for the library GUI only.

No preferences, book data, shortcuts, actions or layouts are modified.
The main GUI opts in before creating QApplication. The classic appearance
can be recovered for a single process via CALIBRE_CLASSIC_APPEARANCE=1.
"""
import os
import random
import struct
import tempfile
import zlib
from functools import lru_cache
from pathlib import Path

from qt.core import QColor, QIcon, QPalette, QPixmap

enabled = False


def enable():
    global enabled
    enabled = os.environ.get('CALIBRE_CLASSIC_APPEARANCE') != '1'


def palette(dark):
    p = QPalette()
    colors = {
        'Window': '#35251d' if dark else '#eee1c4',
        'WindowText': '#f5e5c4' if dark else '#302219',
        'Base': '#241c17' if dark else '#f5e9ce',
        'AlternateBase': '#30231b' if dark else '#e9d9b9',
        'Text': '#f5e5c4' if dark else '#302219',
        'Button': '#483326' if dark else '#e5d1a9',
        'ButtonText': '#f5e5c4' if dark else '#39291b',
        'ToolTipBase': '#f2e2ba',
        'ToolTipText': '#332316',
        'PlaceholderText': '#b7a185' if dark else '#82715d',
        'BrightText': '#f4c67b' if dark else '#8a241d',
        'Link': '#e2ba6f' if dark else '#245d4c',
        'LinkVisited': '#d0a269' if dark else '#795333',
        'Highlight': '#365744' if dark else '#38583f',
        'HighlightedText': '#fff2d4',
        'Accent': '#bd9252' if dark else '#97682e',
        'Light': '#b99059',
        'Midlight': '#8a6947',
        'Mid': '#ad8450',
        'Dark': '#51371f',
        'Shadow': '#251810',
    }
    for role, color in colors.items():
        p.setColor(getattr(QPalette.ColorRole, role), QColor(color))
    for role in ('Text', 'WindowText', 'ButtonText', 'HighlightedText'):
        p.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role),
                   QColor('#a08b72' if dark else '#93836a'))
    return p


def _chunk(kind, data):
    return struct.pack('>I', len(data)) + kind + data + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff)


def _texture(path, color, seed, strength):
    # Small seamless-looking grain tile; no external image resources or settings.
    rng = random.Random(seed)
    w = h = 128
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            noise = rng.randint(-strength, strength)
            for c in color:
                raw.append(max(0, min(255, c + noise)))
    path.write_bytes(b'\x89PNG\r\n\x1a\n' +
                     _chunk(b'IHDR', struct.pack('>2I5B', w, h, 8, 2, 0, 0, 0)) +
                     _chunk(b'IDAT', zlib.compress(raw, 9)) + _chunk(b'IEND', b''))


@lru_cache(maxsize=1)
def textures():
    # Keep the temporary directory alive for the application's lifetime.
    tmp = tempfile.TemporaryDirectory(prefix='calibre-study-')
    files = {}
    for name, color, seed, strength in (
        ('leather', (54, 32, 22), 41, 7),
        ('green', (27, 45, 34), 42, 4),
        ('paper', (245, 233, 206), 43, 4),
        ('darkpaper', (38, 29, 23), 44, 3),
    ):
        path = Path(tmp.name) / (name + '.png')
        _texture(path, color, seed, strength)
        files[name] = path.as_posix()
    return tmp, files


def surface(name, fallback):
    try:
        path = textures()[1][name]
        # QSS paths are quoted to support spaces and Windows paths.
        return 'background-color: ' + fallback + '; background-image: url("' + path + '"); background-repeat: repeat;'
    except OSError:
        return 'background-color: ' + fallback + ';'


def stylesheet(dark):
    paper = surface('darkpaper' if dark else 'paper', '#261d17' if dark else '#f5e9ce')
    leather = surface('leather', '#362016')
    green = surface('green', '#1b2d22')
    fg = '#f5e5c4' if dark else '#302219'
    panel = '#35251d' if dark else '#eee1c4'
    field = '#241c17' if dark else '#f5e9ce'
    muted = '#b7a185' if dark else '#82715d'
    btn_top = '#63452d' if dark else '#f4e5c6'
    btn_bottom = '#3d2a1d' if dark else '#d6b98a'
    # No fixed sizes, padding overrides, widget reparenting or removed controls.
    return f"""
QMainWindow, QDialog {{ background-color: {panel}; color: {fg}; }}
QToolBar, QMenuBar, QStatusBar {{
    {leather} color: #f5e4be;
    border: 1px solid #987044;
}}
QStatusBar QLabel, QStatusBar QToolButton, QMenuBar::item {{ color: #f5e4be; }}
QToolBar QToolButton {{
    color: #f5e4be; background: transparent; border: 1px solid transparent; border-radius: 3px;
}}
QToolBar QToolButton:hover, QMenuBar::item:selected, QStatusBar QToolButton:hover {{
    background-color: #604527; border: 1px solid #caa05e; color: #fff0cf;
}}
QToolBar QToolButton:checked, QToolBar QToolButton:pressed, QMenuBar::item:pressed {{
    background-color: #253f30; border: 1px solid #c69c5c; color: #fff0cf;
}}
QToolBar QToolButton:disabled, QStatusBar QToolButton:disabled {{ color: #a18b70; }}
QToolBar::separator {{ background-color: #9a7041; }}
QMenu {{ {paper} color: {fg}; border: 1px solid #9c7544; }}
QMenu::item:selected {{ background-color: #38583f; color: #fff2d4; }}
QMenu::item:disabled {{ color: {muted}; }}
QMenu::separator {{ height: 1px; background: #b39464; }}
QPushButton, QToolButton, QComboBox {{
    color: {fg}; border: 1px solid #9f7949; border-radius: 3px;
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 {btn_top},stop:1 {btn_bottom});
}}
QPushButton:hover, QToolButton:hover, QComboBox:hover {{ border-color: #c79b55; }}
QPushButton:pressed, QToolButton:pressed, QPushButton:checked, QToolButton:checked {{
    background-color: #38583f; color: #fff2d4; border-color: #c6a260;
}}
QPushButton:disabled, QToolButton:disabled, QComboBox:disabled {{ color: {muted}; }}
QPushButton:default {{ border-color: #bb8e4b; }}
QLineEdit, QSpinBox, QDoubleSpinBox, QDateEdit, QTimeEdit, QDateTimeEdit,
QPlainTextEdit, QTextEdit {{
    background-color: {field}; color: {fg}; border: 1px solid #b08b55; border-radius: 3px;
    selection-background-color: #38583f; selection-color: #fff2d4;
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus, QTextEdit:focus {{
    border-color: #c8a05a;
}}
QTableView, QTreeView, QListView {{
    background-color: palette(base); alternate-background-color: palette(alternate-base);
    color: palette(text); border: 1px solid #a78552; gridline-color: {'#614832' if dark else '#d2bd97'};
    selection-background-color: #38583f; selection-color: #fff2d4;
}}
QHeaderView {{ background-color: #493021; color: #f5e4be; }}
QHeaderView::section {{
    background: qlineargradient(x1:0,y1:0,x2:0,y2:1,stop:0 #64442b,stop:1 #3e291b);
    color: #f5e4be; border: 0; border-right: 1px solid #987044; border-bottom: 1px solid #987044;
}}
QHeaderView::section:hover {{ background-color: #735332; }}
QTableCornerButton::section {{ background-color: #493021; border: 1px solid #987044; }}
QTabWidget::pane, QGroupBox {{ border: 1px solid #a78552; border-radius: 3px; }}
QTabBar::tab {{ background-color: {btn_bottom}; color: {fg}; border: 1px solid #a78552; }}
QTabBar::tab:selected {{ background-color: #38583f; color: #fff2d4; border-color: #c5a060; font-style: normal; }}
QTabBar::tab:hover:!selected {{ border-color: #c5a060; }}
QScrollBar:vertical, QScrollBar:horizontal {{ background-color: {panel}; }}
QScrollBar::handle:vertical, QScrollBar::handle:horizontal {{
    background: qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #b28d59,stop:1 #7a5431);
    border: 1px solid #8e6b42; border-radius: 4px;
}}
QScrollBar::handle:hover {{ background-color: #c7a66e; }}
QSplitter::handle {{ background-color: #a78552; }}
QProgressBar {{ background-color: {field}; color: {fg}; border: 1px solid #a78552; border-radius: 3px; }}
QProgressBar::chunk {{ background-color: #67805a; }}
QToolTip {{ background-color: #f2e2ba; color: #332316; border: 1px solid #a78552; }}
TagsView {{ {green} color: #f5e4be; alternate-background-color: #233b2c; border: 1px solid #b18b53; }}
GridView {{ border: 1px solid #a78552;
    selection-background-color: {'#6b5031' if dark else '#ddc18b'};
    selection-color: {fg}; }}
"""


def tag_style():
    return """
        QTreeView { color: #f5e4be; }
        QTreeView::item:selected { background-color: #416047; border: 1px solid #b18b53; color: #f5e4be; }
        QTreeView::item:hover { background-color: #c6a56c; border: 1px solid #e1c88e; color: #302219; }
    """


def grid_color(dark):
    return (38, 29, 23) if dark else (245, 233, 206)


def grid_texture(dark):
    try:
        return QPixmap(textures()[1]['darkpaper' if dark else 'paper'])
    except OSError:
        return QPixmap()


# Hand-drawn vector icons for common actions, in the same brass-and-leather
# style. Unknown icons, custom user themes and status icons retain their meaning.
_BOOK = '<rect x="8" y="5" width="30" height="38" rx="3" fill="#31533f"/><path d="M14 5V43M19 13H32M19 19H30M19 35H32"/>'
_OPEN = '<path d="M24 12Q15 4 4 8V37Q15 34 24 43Q33 34 44 37V8Q33 4 24 12Z" fill="#e8d3a4"/><path d="M24 12V43M10 16L19 19M10 23L19 26M29 19L38 16M29 26L38 23"/>'
_DOC = '<rect x="9" y="5" width="30" height="38" rx="2" fill="#e8d3a4"/><path d="M15 14H32M15 21H32M15 28H29M15 35H25"/>'
_GLOBE = '<circle cx="24" cy="22" r="17" fill="#31533f"/><ellipse cx="24" cy="22" rx="8" ry="17"/><path d="M7 22H41M11 12H37M11 32H37M24 39V44M12 44H36"/>'
_ARROW = '<path d="M24 5V30M14 20L24 30L34 20" stroke-width="5"/><path d="M8 31V42H40V31" fill="none"/>'
_LIBRARY = '<rect x="7" y="7" width="10" height="34" rx="1" fill="#31533f"/><rect x="19" y="5" width="10" height="36" rx="1" fill="#795033"/><path d="M31 9L39 7L46 39L37 41Z" fill="#a87545"/><path d="M9 14H15M21 12H27M9 34H15M21 34H27"/>'
_PENCIL = '<path d="M11 35L8 42L16 40L41 15L34 8Z" fill="url(#brass)"/><path d="M29 13L36 20M11 35L16 40"/>'
_ICONS = {
    'add_book.png': _BOOK + '<path d="M34 25V43M25 34H43" stroke="#312016" stroke-width="8"/><path d="M34 25V43M25 34H43" stroke="#e3bc70" stroke-width="4"/>',
    'edit_input.png': _DOC + _PENCIL,
    'convert.png': '<path d="M9 22A15 15 0 0 1 36 13L41 18M41 7V18H30M39 26A15 15 0 0 1 12 35L7 30M7 41V30H18" fill="none" stroke-width="4"/>',
    'view.png': _OPEN,
    'library.png': _LIBRARY,
    'lt.png': _LIBRARY,
    'save.png': '<rect x="6" y="6" width="36" height="36" rx="3" fill="#795033"/><path d="M13 6V20H35V6M12 42V28H36V42" fill="#e8d3a4"/><path d="M26 8V17"/>',
    'send-to-device.png': '<rect x="10" y="4" width="28" height="40" rx="4" fill="#31533f"/><path d="M16 12H32M24 15V32M17 25L24 32L31 25M21 39H27"/>',
    'device.png': '<rect x="10" y="4" width="28" height="40" rx="4" fill="#31533f"/><rect x="15" y="9" width="18" height="26" fill="#e8d3a4"/><path d="M21 40H27"/>',
    'get_books.png': _GLOBE,
    'download.png': _ARROW,
    'news.png': _DOC,
    'fetch-news.png': _DOC,
    'help.png': '<circle cx="24" cy="24" r="19" fill="#795033"/><path d="M17 17A7 7 0 1 1 27 23Q24 25 24 30M24 36H24.2" fill="none" stroke-width="4"/>',
    'config.png': '<circle cx="24" cy="24" r="13" fill="#795033" stroke-width="5"/><circle cx="24" cy="24" r="5" fill="#312016"/><path d="M24 4V11M24 37V44M4 24H11M37 24H44M10 10L15 15M33 33L38 38M38 10L33 15M15 33L10 38" stroke-width="5"/>',
    'trash.png': '<path d="M12 15L15 42H33L36 15Z" fill="#795033"/><path d="M8 14H40M17 14V7H31V14M21 21V35M27 21V35" fill="none" stroke-width="3"/>',
    'remove_books.png': '<path d="M12 15L15 42H33L36 15Z" fill="#795033"/><path d="M8 14H40M17 14V7H31V14M21 21V35M27 21V35" fill="none" stroke-width="3"/>',
    'user_profile.png': '<circle cx="24" cy="15" r="9" fill="url(#brass)"/><path d="M7 42V35Q7 25 24 25Q41 25 41 35V42Z" fill="#795033"/>',
    'tb_series.png': _LIBRARY,
    'tb_authors.png': '<circle cx="24" cy="15" r="9" fill="url(#brass)"/><path d="M7 42V35Q7 25 24 25Q41 25 41 35V42Z" fill="#795033"/>',
    'tb_publisher.png': '<path d="M5 17L24 5L43 17ZM10 20V37M20 20V37M28 20V37M38 20V37M5 41H43" fill="none" stroke-width="4"/>',
    'tb_tags.png': '<path d="M6 7H25L43 25L25 43L6 25Z" fill="#795033"/><circle cx="15" cy="16" r="4" fill="#312016"/>',
    'tb_formats.png': _DOC,
    'tb_languages.png': _GLOBE,
}


@lru_cache(maxsize=96)
def icon(name):
    art = _ICONS.get(name)
    if not art:
        return None
    ans = QIcon()
    # Rasterize SVG at each supported size, preserving Qt's normal icon behavior.
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 48 48" width="48" height="48">'
           '<defs><linearGradient id="brass" x1="0" y1="0" x2="0" y2="1">'
           '<stop stop-color="#f0d79a"/><stop offset="1" stop-color="#aa7739"/>'
           '</linearGradient></defs><g stroke="#d5ae6a" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" fill="none">'
           + art + '</g></svg>')
    for size in (16, 24, 32, 48, 64, 96):
        pm = QPixmap()
        data = svg.replace('width="48" height="48"', f'width="{size}" height="{size}"').encode()
        # Auto-detect SVG to avoid Qt binding differences in the format argument.
        if pm.loadFromData(data):
            ans.addPixmap(pm)
    return None if ans.isNull() else ans
