"""Read-only batch extraction of selected CBZ pages."""

import os
import re
import zipfile
from pathlib import Path
from io import BytesIO

from qt.core import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QIcon, QPixmap,
    QSize, Qt, QVBoxLayout, QPushButton, QProgressDialog, QApplication,
)
from calibre.gui2 import error_dialog, info_dialog
from calibre.ebooks.comic.input import find_pages
from calibre.utils.filenames import sanitize_file_name


def parse_pages(value):
    pages = set()
    for part in re.split(r'[,、\s]+', value.strip()):
        match = re.fullmatch(r'([0-9]+)(?:-([0-9]+))?', part)
        if not match:
            raise ValueError('ページ番号を 1,2,5-8 の形式で指定してください。')
        first = int(match[1])
        last = int(match[2] or first)
        if not 1 <= first <= last <= 100000 or last - first > 999:
            raise ValueError('ページ範囲が不正です。')
        pages.update(range(first, last + 1))
        if len(pages) > 1000:
            raise ValueError('一度に指定できるページは1000までです。')
    return sorted(pages)


def archive_pages(z):
    names = [i.filename for i in z.infolist() if not i.is_dir()
             and not any(p.startswith('.') for p in i.filename.split('/'))]
    return find_pages(dict.fromkeys(names))


def extract_pages(action):
    gui = action.gui
    db = gui.current_db.new_api
    ids = tuple(gui.library_view.get_selected_ids())
    if not ids:
        return error_dialog(gui, 'ページ画像を一括抽出', '書籍を選択してください。', show=True)
    dlg = QDialog(gui)
    dlg.setWindowTitle('ページ画像を一括抽出')
    dlg.resize(760, 620)
    layout = QVBoxLayout(dlg)
    layout.addWidget(QLabel(f'{len(ids)}冊を選択中（CBZ対象・元書籍は変更しません）'))
    row = QHBoxLayout()
    origin = QComboBox()
    origin.addItems(['末尾から数える', '先頭から数える'])
    row.addWidget(origin)
    page = QLineEdit('1')
    page.setPlaceholderText('1,2,5-8')
    row.addWidget(page)
    row.addWidget(QLabel('ページ目'))
    fmt = QComboBox()
    fmt.addItems(['元画像のまま', 'JPG', 'PNG'])
    row.addWidget(fmt)
    layout.addLayout(row)
    layout.addWidget(QLabel('末尾から1 = 最後の画像。プレビューのチェックを外すと保存対象から除外できます。'))
    preview = QPushButton('プレビューを更新')
    layout.addWidget(preview)
    items = QListWidget()
    items.setViewMode(QListWidget.ViewMode.IconMode)
    items.setIconSize(QSize(140, 190))
    items.setGridSize(QSize(175, 240))
    items.setResizeMode(QListWidget.ResizeMode.Adjust)
    items.setWordWrap(True)
    layout.addWidget(items)
    status = QLabel('')
    layout.addWidget(status)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
    layout.addWidget(buttons)
    save = buttons.button(QDialogButtonBox.StandardButton.Save)
    save.setText('選択画像を保存')
    save.setEnabled(False)
    errors = []
    busy = False

    def invalidate(*args):
        items.clear()
        save.setEnabled(False)
        status.setText('プレビューを更新してください。')

    def refresh():
        nonlocal busy
        if busy:
            return
        try:
            requested = parse_pages(page.text())
        except ValueError as exc:
            return error_dialog(dlg, 'ページ指定', str(exc), show=True)
        busy = True
        items.clear()
        errors.clear()
        save.setEnabled(False)
        preview.setEnabled(False)
        page.setEnabled(False)
        origin.setEnabled(False)
        reverse = origin.currentIndex() == 0
        progress = QProgressDialog('画像を確認しています…', 'キャンセル', 0, len(ids), dlg)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        try:
            for count, bid in enumerate(ids):
                if progress.wasCanceled():
                    break
                title = db.field_for('title', bid) or str(bid)
                series = db.field_for('series', bid)
                index = db.field_for('series_index', bid)
                label = f'{series} {index:g}' if series and index is not None else title
                try:
                    path = db.format_abspath(bid, 'CBZ')
                    if not path:
                        raise ValueError('CBZなし')
                    with zipfile.ZipFile(path) as z:
                        names = archive_pages(z)
                        for n in requested:
                            if progress.wasCanceled():
                                break
                            if n > len(names):
                                errors.append(f'{label}: {n}ページ目なし')
                                continue
                            actual = len(names) - n if reverse else n - 1
                            name = names[actual]
                            if z.getinfo(name).file_size > 128 * 1024 * 1024:
                                errors.append(f'{label}: 画像が大きすぎます')
                                continue
                            blob = z.read(name)
                            pix = QPixmap()
                            if not pix.loadFromData(blob):
                                errors.append(f'{label}: 画像を開けません: {name}')
                                continue
                            item = QListWidgetItem(QIcon(pix.scaled(140, 190, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)),
                                                   f'{label}\n{"末尾" if reverse else "先頭"} {n} / 全{len(names)}')
                            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                            item.setCheckState(Qt.CheckState.Checked)
                            item.setData(Qt.ItemDataRole.UserRole, (bid, path, name, label, actual + 1))
                            items.addItem(item)
                            QApplication.processEvents()
                except Exception as exc:
                    errors.append(f'{label}: {exc}')
                progress.setValue(count + 1)
        finally:
            progress.hide()
            progress.deleteLater()
            busy = False
            preview.setEnabled(True)
            page.setEnabled(True)
            origin.setEnabled(True)
            save.setEnabled(items.count() > 0)
            status.setText(f'{items.count()}画像 / スキップ・エラー {len(errors)}件')
            status.setToolTip('\n'.join(errors))

    def export():
        if busy:
            return
        chosen = [items.item(i).data(Qt.ItemDataRole.UserRole) for i in range(items.count())
                  if items.item(i).checkState() == Qt.CheckState.Checked]
        if not chosen:
            return error_dialog(dlg, '画像抽出', '保存する画像をチェックしてください。', show=True)
        directory = QFileDialog.getExistingDirectory(dlg, '保存先フォルダを選択')
        if not directory:
            return
        from PIL import Image
        mode = fmt.currentIndex()
        report = list(errors)
        saved = 0
        progress = QProgressDialog('画像を保存しています…', 'キャンセル', 0, len(chosen), dlg)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        try:
            for count, (bid, path, name, label, actual) in enumerate(chosen):
                if progress.wasCanceled():
                    break
                try:
                    if gui.current_db.new_api is not db or db.format_abspath(bid, 'CBZ') != path:
                        raise ValueError('書籍の場所が変更されました')
                    with zipfile.ZipFile(path) as z:
                        if z.getinfo(name).file_size > 128 * 1024 * 1024:
                            raise ValueError('画像が大きすぎます')
                        blob = z.read(name)
                    ext = Path(name).suffix.lower()
                    if mode:
                        with Image.open(BytesIO(blob)) as image:
                            buffer = BytesIO()
                            if mode == 1:
                                image.convert('RGB').save(buffer, 'JPEG', quality=100, subsampling=0)
                                ext = '.jpg'
                            else:
                                image.save(buffer, 'PNG')
                                ext = '.png'
                            blob = buffer.getvalue()
                    stem = sanitize_file_name(f'{label}_p{actual:04d}')[:150]
                    suffix = 0
                    while True:
                        dest = Path(directory) / (stem + (f'_{suffix}' if suffix else '') + ext)
                        try:
                            with dest.open('xb') as stream:
                                stream.write(blob)
                            break
                        except FileExistsError:
                            suffix += 1
                    saved += 1
                except Exception as exc:
                    report.append(f'{label}: {exc}')
                progress.setValue(count + 1)
                QApplication.processEvents()
        finally:
            progress.hide()
            progress.deleteLater()
        info_dialog(dlg, '画像抽出結果', f'{saved}/{len(chosen)}画像を保存しました。',
                    det_msg='\n'.join(report), show=True)

    page.textChanged.connect(invalidate)
    origin.currentIndexChanged.connect(invalidate)
    preview.clicked.connect(refresh)
    buttons.rejected.connect(dlg.reject)
    buttons.accepted.connect(export)
    dlg.exec()
