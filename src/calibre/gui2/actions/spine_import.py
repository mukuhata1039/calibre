"""Assign local numbered spine images to books by series index."""
import re
import unicodedata
from collections import defaultdict, Counter
from io import BytesIO
from pathlib import Path
from decimal import Decimal, InvalidOperation

from PIL import Image, ImageOps
from qt.core import (
    Qt, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QCheckBox, QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView,
    QPixmap, QIcon, QSize,
)
from calibre.gui2 import error_dialog, info_dialog, question_dialog
from calibre.gui2.actions.spine_manager import SPINE, selected, identity, existing, refresh_shelf

EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp'}


def volume_number(filename):
    stem = unicodedata.normalize('NFKC', Path(filename).stem).strip()
    # Only the final number is interpreted as a volume, not digits in a series title.
    match = re.search(r'(?<![\d.])(\d+(?:\.\d+)?)\s*(?:巻|冊)?$', stem)
    return Decimal(match[1]) if match else None


def index_number(value):
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n >= 0 else None
    except (InvalidOperation, ValueError):
        return None


def natural_key(path):
    return tuple((0, int(x)) if x.isdecimal() else (1, x.casefold())
                 for x in re.split(r'(\d+)', unicodedata.normalize('NFKC', path.name)))


def read_image(path):
    if path.stat().st_size > 128 * 1024 * 1024:
        raise ValueError('画像ファイルが大きすぎます')
    blob = path.read_bytes()
    with Image.open(BytesIO(blob)) as src:
        if src.width * src.height > 100_000_000:
            raise ValueError('画像が大きすぎます')
        im = ImageOps.exif_transpose(src)
        if im.height < im.width * 3:
            raise ValueError('背表紙として縦長ではありません')
        if src.format == 'JPEG' and src.getexif().get(274, 1) == 1 and src.mode == 'RGB':
            src.load()
            data = blob
        else:
            if 'A' in im.getbands() or 'transparency' in im.info:
                rgba = im.convert('RGBA')
                rgb = Image.new('RGB', rgba.size, 'white')
                rgb.paste(rgba, mask=rgba.getchannel('A'))
            else:
                rgb = im.convert('RGB')
            buf = BytesIO()
            rgb.save(buf, 'JPEG', quality=100, subsampling=0)
            data = buf.getvalue()
        thumb = im.convert('RGB')
        thumb.thumbnail((100, 250))
        buf = BytesIO()
        thumb.save(buf, 'PNG')
        pix = QPixmap()
        pix.loadFromData(buf.getvalue())
        return data, pix


def import_spines(action):
    gui = action.gui
    db, ids = selected(action)
    if not ids:
        return error_dialog(gui, '背表紙を一括登録', '書籍を選択してください。', show=True)
    keys = {bid: identity(db, bid) for bid in ids}
    series = {key[2] for key in keys.values()}
    if len(series) != 1 or not next(iter(series)):
        return error_dialog(gui, '背表紙を一括登録', '同じシリーズの書籍を選択してください。', show=True)
    numbers = {bid: index_number(key[3]) for bid, key in keys.items()}
    counts = Counter(numbers.values())
    ids = sorted(ids, key=lambda bid: (numbers[bid] is None, numbers[bid] or Decimal(0), bid))
    folder = QFileDialog.getExistingDirectory(gui, '背表紙画像のフォルダを選択')
    if not folder:
        return
    try:
        paths = sorted((p for p in Path(folder).iterdir()
                        if p.is_file() and p.suffix.lower() in EXTENSIONS), key=natural_key)
    except OSError as exc:
        return error_dialog(gui, '背表紙を一括登録', str(exc), show=True)
    if not paths:
        return error_dialog(gui, '背表紙を一括登録', '対応する画像がありません。', show=True)
    candidates = defaultdict(list)
    for path in paths:
        n = volume_number(path.name)
        if n is not None:
            candidates[n].append(path)

    dlg = QDialog(gui)
    dlg.setWindowTitle('背表紙を一括登録')
    dlg.resize(1000, 760)
    layout = QVBoxLayout(dlg)
    layout.addWidget(QLabel(f'{next(iter(series))}：{len(ids)}冊 / 画像{len(paths)}枚'))
    info = QLabel('シリーズ番号とファイル名末尾の数字を照合。欠番・重複は未指定にします。')
    info.setWordWrap(True)
    layout.addWidget(info)
    table = QTableWidget(len(ids), 4)
    table.setHorizontalHeaderLabels(['巻数・タイトル', '画像ファイル', 'プレビュー', '状態'])
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    header = table.horizontalHeader()
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    table.setColumnWidth(2, 100)
    table.setColumnWidth(3, 160)
    layout.addWidget(table, 1)
    overwrite = QCheckBox('登録済みの背表紙も上書きする')
    layout.addWidget(overwrite)
    status = QLabel()
    layout.addWidget(status)
    row = QHBoxLayout()
    auto = QPushButton('自動照合に戻す')
    save = QPushButton('一括登録')
    close = QPushButton('閉じる')
    for button in (auto, save, close):
        row.addWidget(button)
    layout.addLayout(row)
    combos, previews, states = {}, {}, {}
    cache = {}
    registered = {bid: existing(db, bid) for bid in ids}

    def image(path):
        if path not in cache:
            try:
                cache[path] = read_image(Path(path))
            except Exception as exc:
                cache[path] = str(exc)
        val = cache[path]
        if isinstance(val, str):
            raise ValueError(val)
        return val

    def refresh(*args):
        assignments = Counter(c.currentData() for c in combos.values() if c.currentData())
        ready = 0
        for bid in ids:
            c = combos[bid]
            path = c.currentData()
            p = previews[bid]
            p.clear()
            if not path:
                text = '未指定'
                if len(candidates.get(numbers[bid], [])) > 1 or counts[numbers[bid]] > 1:
                    text = '番号重複・要指定'
            else:
                try:
                    _, pix = image(path)
                    p.setPixmap(pix.scaled(QSize(80, 180), Qt.AspectRatioMode.KeepAspectRatio,
                                           Qt.TransformationMode.SmoothTransformation))
                    if assignments[path] > 1:
                        text = '画像重複・要修正'
                    elif registered[bid] and not overwrite.isChecked():
                        text = '登録済み・スキップ'
                    else:
                        text = '上書き' if registered[bid] else '登録可能'
                        ready += 1
                except Exception as exc:
                    text = '画像エラー: ' + str(exc)
            states[bid].setText(text)
            states[bid].setToolTip(text)
        status.setText(f'{ready}/{len(ids)}冊を登録可能')
        save.setEnabled(ready > 0)

    def assign():
        for bid, combo in combos.items():
            n = numbers[bid]
            options = candidates.get(n, [])
            path = options[0] if n is not None and counts[n] == 1 and len(options) == 1 else None
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(str(path)) if path else 0)
            combo.blockSignals(False)
        refresh()

    for i, bid in enumerate(ids):
        title, _, _, idx = keys[bid]
        table.setItem(i, 0, QTableWidgetItem(f'{idx:g}巻 / {title}' if idx is not None else title))
        combo = QComboBox()
        combo.addItem('登録しない・未指定', None)
        for path in paths:
            combo.addItem(path.name, str(path))
        # Store Path consistently as strings in Qt item data for portable bindings.
        combos[bid] = combo
        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        previews[bid] = preview
        state = QLabel()
        state.setWordWrap(True)
        states[bid] = state
        table.setCellWidget(i, 1, combo)
        table.setCellWidget(i, 2, preview)
        table.setCellWidget(i, 3, state)
        table.setRowHeight(i, 190)
        combo.currentIndexChanged.connect(refresh)

    def write():
        assignments = Counter(c.currentData() for c in combos.values() if c.currentData())
        targets = []
        for bid, combo in combos.items():
            path = combo.currentData()
            if not path or assignments[path] != 1:
                continue
            if registered[bid] and not overwrite.isChecked():
                continue
            try:
                data, _ = image(path)
                targets.append((bid, data))
            except Exception:
                continue
        if not targets or not question_dialog(dlg, '背表紙を一括登録', f'{len(targets)}冊の背表紙を登録しますか？'):
            return
        done, failures = 0, []
        for bid, data in targets:
            try:
                if gui.current_db.new_api is not db or identity(db, bid) != keys[bid]:
                    raise ValueError('ライブラリまたは書籍が変更されました')
                if existing(db, bid) and not overwrite.isChecked():
                    raise ValueError('登録済みのためスキップ')
                if not db.add_extra_files(bid, {SPINE: BytesIO(data)}, replace=overwrite.isChecked(),
                                          auto_rename=False).get(SPINE):
                    raise ValueError('保存失敗')
                registered[bid] = True
                done += 1
            except Exception as exc:
                failures.append(f'{keys[bid][0]}: {exc}')
        if done:
            refresh_shelf(gui)
        refresh()
        info_dialog(dlg, '背表紙を一括登録', f'{done}/{len(targets)}冊を登録しました。',
                    det_msg='\n'.join(failures), show=True)

    auto.clicked.connect(assign)
    overwrite.toggled.connect(refresh)
    save.clicked.connect(write)
    close.clicked.connect(dlg.reject)
    assign()
    dlg.exec()
