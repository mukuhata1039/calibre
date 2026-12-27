"""Join CBZ cover pages and extract spines at their original resolution."""
import zipfile
from io import BytesIO
from pathlib import Path

from qt.core import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QSpinBox, QPushButton,
    QVBoxLayout, QListWidget, QListWidgetItem, QPixmap, QIcon, QSize,
    Qt, QWidget, QPainter, QColor, QPen, QRectF, QProgressDialog,
    QFileDialog, QApplication,
)
from calibre.gui2 import error_dialog, info_dialog, question_dialog
from calibre.gui2.actions.extract_comic_pages import archive_pages
from calibre.gui2.actions.spine_manager import SPINE, existing, identity, refresh_shelf
from calibre.utils.filenames import sanitize_file_name


def joined_pages(path, left, right, reverse):
    from PIL import Image, ImageOps
    with zipfile.ZipFile(path) as z:
        names = archive_pages(z)
        images = []
        for n in (left, right):
            if not 1 <= n <= len(names):
                raise ValueError(f'{n}ページ目が存在しません（全{len(names)}ページ）')
            name = names[-n if reverse else n - 1]
            if z.getinfo(name).file_size > 128 * 1024 * 1024:
                raise ValueError('画像が大きすぎます')
            with Image.open(BytesIO(z.read(name))) as src:
                images.append(ImageOps.exif_transpose(src).convert('RGB'))
    a, b = images
    h = max(a.height, b.height)
    if h > 16000:
        raise ValueError('画像が大きすぎます')
    widths = [max(1, round(i.width * h / i.height)) for i in images]
    if sum(widths) * h > 100_000_000:
        raise ValueError('結合画像が大きすぎます')
    a, b = [i if i.height == h else i.resize((w, h), Image.Resampling.LANCZOS)
            for i, w in zip(images, widths)]
    result = Image.new('RGB', (a.width + b.width, h), 'white')
    result.paste(a, (0, 0))
    result.paste(b, (a.width, 0))
    return result, a.width


def crop_spine(im, seam, bounds):
    l, t, r, b = bounds
    h = im.height
    box = (round(seam + l*h), round(t*h), round(seam + r*h), round(b*h))
    if not (0 <= box[0] < box[2] <= im.width and 0 <= box[1] < box[3] <= h):
        raise ValueError('切り抜き範囲が画像外です')
    out = im.crop(box)
    if out.height < out.width * 3:
        raise ValueError('背表紙の範囲が広すぎます')
    return out


def pixmap(im, limit):
    thumb = im.copy()
    thumb.thumbnail(limit)
    buf = BytesIO()
    thumb.save(buf, 'PNG')
    p = QPixmap()
    p.loadFromData(buf.getvalue())
    return p


class CropCanvas(QWidget):
    def __init__(self, parent, changed):
        super().__init__(parent)
        self.setMinimumSize(360, 320)
        self.changed = changed
        self.image = self.pix = self.start = None
        self.seam = 0
        self.bounds = (-0.035, 0, 0.035, 1)

    def set_image(self, im, seam, bounds=None):
        self.image, self.seam = im, seam
        self.pix = pixmap(im, (1800, 1800))
        self.bounds = bounds if bounds is not None else (-0.035, 0, 0.035, 1)
        self.start = None
        self.update()

    def target(self):
        if self.image is None:
            return QRectF()
        scale = min(self.width()/self.image.width, self.height()/self.image.height)
        w, h = self.image.width*scale, self.image.height*scale
        return QRectF((self.width()-w)/2, (self.height()-h)/2, w, h)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#555555'))
        if self.pix is None:
            return
        rect = self.target()
        p.drawPixmap(rect, self.pix, QRectF(self.pix.rect()))
        h = rect.height()
        x = rect.left() + self.seam/self.image.height*h
        p.setPen(QPen(QColor('#00bfff'), 1))
        line = QRectF(x, rect.top(), 0, h)
        p.drawLine(line.topLeft(), line.bottomLeft())
        l,t,r,b = self.bounds
        p.setPen(QPen(QColor('#ffcc00'), 2))
        p.drawRect(QRectF(x+l*h, rect.top()+t*h, (r-l)*h, (b-t)*h))

    def coordinate(self, pos):
        rect = self.target()
        h = rect.height()
        x = min(rect.right(), max(rect.left(), pos.x()))
        y = min(rect.bottom(), max(rect.top(), pos.y()))
        return ((x-rect.left())/h-self.seam/self.image.height, (y-rect.top())/h)

    def mousePressEvent(self, ev):
        if self.image is not None and ev.button() == Qt.MouseButton.LeftButton:
            self.start = self.coordinate(ev.position())

    def mouseMoveEvent(self, ev):
        if self.start is not None:
            x,y = self.coordinate(ev.position())
            a,b = self.start
            self.bounds = (min(a,x), min(b,y), max(a,x), max(b,y))
            self.update()

    def mouseReleaseEvent(self, ev):
        if self.start is not None:
            self.mouseMoveEvent(ev)
            self.start = None
            self.changed()


def create_spines(action):
    gui = action.gui
    db = gui.current_db.new_api
    ids = tuple(gui.library_view.get_selected_ids())
    if not ids:
        return error_dialog(gui, '背表紙作成', '書籍を選択してください。', show=True)
    dlg = QDialog(gui)
    dlg.setWindowTitle('2ページ結合・背表紙を一括作成')
    dlg.resize(1050, 800)
    layout = QVBoxLayout(dlg)
    layout.addWidget(QLabel('左右のページを指定し、結合画像上で背表紙をドラッグ選択してください。'))
    row = QHBoxLayout()
    origin = QComboBox()
    origin.addItems(['末尾から数える', '先頭から数える'])
    row.addWidget(origin)
    left, right = QSpinBox(), QSpinBox()
    for spin, value in ((left, 2), (right, 1)):
        spin.setRange(1, 100000)
        spin.setValue(value)
    row.addWidget(QLabel('左ページ'))
    row.addWidget(left)
    row.addWidget(QLabel('右ページ'))
    row.addWidget(right)
    swap = QPushButton('左右入替')
    row.addWidget(swap)
    reference = QComboBox()
    records = {}
    for bid in ids:
        key = identity(db, bid)
        title, authors, series, index = key
        label = f'{series} {index:g}' if series and index is not None else title
        path = db.format_abspath(bid, 'CBZ')
        records[bid] = (key, label, path)
        if path:
            reference.addItem(label, bid)
    row.addWidget(QLabel('基準書籍'))
    row.addWidget(reference, 1)
    load = QPushButton('結合表示')
    row.addWidget(load)
    layout.addLayout(row)
    if not reference.count():
        return error_dialog(gui, '背表紙作成', '選択書籍にCBZがありません。', show=True)
    status = QLabel('結合表示を押してください。')
    crop_preview = QLabel()
    crop_preview.setMinimumWidth(100)
    crop_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
    items = QListWidget()
    items.setViewMode(QListWidget.ViewMode.IconMode)
    items.setIconSize(QSize(55, 180))
    items.setGridSize(QSize(135, 230))
    items.setResizeMode(QListWidget.ResizeMode.Adjust)
    batch = QPushButton('全冊プレビュー')
    save = QPushButton('背表紙として登録')
    export = QPushButton('JPGとして保存')
    close = QPushButton('閉じる')
    results = {}
    errors = []
    busy = False

    def invalidate_results():
        results.clear()
        items.clear()
        save.setEnabled(False)
        export.setEnabled(False)

    def changed():
        invalidate_results()
        if canvas.image is None:
            return
        try:
            im = crop_spine(canvas.image, canvas.seam, canvas.bounds)
            crop_preview.setPixmap(pixmap(im, (140, 320)))
            status.setText(f'切り抜き: {im.width} × {im.height}px')
            batch.setEnabled(True)
        except Exception as exc:
            crop_preview.clear()
            status.setText(str(exc))
            batch.setEnabled(False)

    canvas = CropCanvas(dlg, changed)
    area = QHBoxLayout()
    area.addWidget(canvas, 1)
    area.addWidget(crop_preview)
    layout.addLayout(area, 3)
    layout.addWidget(status)
    layout.addWidget(batch)
    layout.addWidget(items, 2)
    bottom = QHBoxLayout()
    for btn in (save, export, close):
        bottom.addWidget(btn)
    layout.addLayout(bottom)
    controls = (origin, left, right, swap, reference, load, batch, save, export, close, canvas, items)
    save.setEnabled(False)
    export.setEnabled(False)
    batch.setEnabled(False)

    def reset(*args):
        invalidate_results()
        canvas.image = canvas.pix = canvas.start = None
        canvas.update()
        crop_preview.clear()
        batch.setEnabled(False)
        status.setText('結合表示を押してください。')

    def load_ref():
        if left.value() == right.value():
            return error_dialog(dlg, 'ページ指定', '異なる2ページを指定してください。', show=True)
        try:
            path = records[reference.currentData()][2]
            im, seam = joined_pages(path, left.value(), right.value(), origin.currentIndex() == 0)
            canvas.set_image(im, seam)
            changed()
        except Exception as exc:
            reset()
            error_dialog(dlg, '結合失敗', str(exc), show=True)

    def swap_pages():
        a,b = left.value(), right.value()
        left.setValue(b)
        right.setValue(a)
        load_ref()

    def refresh_batch():
        nonlocal busy
        if busy or canvas.image is None:
            return
        invalidate_results()
        errors.clear()
        busy = True
        for control in controls:
            control.setEnabled(False)
        bounds = tuple(canvas.bounds)
        l,r,rev = left.value(), right.value(), origin.currentIndex() == 0
        progress = QProgressDialog('背表紙を作成しています…', 'キャンセル', 0, len(ids), dlg)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        try:
            for count, bid in enumerate(ids):
                if progress.wasCanceled():
                    break
                key, label, path = records[bid]
                try:
                    if not path:
                        raise ValueError('CBZなし')
                    im, seam = joined_pages(path, l, r, rev)
                    spine = crop_spine(im, seam, bounds)
                    buf = BytesIO()
                    spine.save(buf, 'JPEG', quality=100, subsampling=0)
                    results[bid] = buf.getvalue()
                    item = QListWidgetItem(QIcon(pixmap(spine, (55, 180))), label)
                    item.setData(Qt.ItemDataRole.UserRole, bid)
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Checked)
                    items.addItem(item)
                except Exception as exc:
                    errors.append(f'{label}: {exc}')
                progress.setValue(count+1)
                QApplication.processEvents()
        finally:
            progress.hide()
            progress.deleteLater()
            busy = False
            for control in controls:
                control.setEnabled(True)
            save.setEnabled(bool(results))
            export.setEnabled(bool(results))
            status.setText(f'{len(results)}/{len(ids)}冊作成、エラー {len(errors)}件（不要な画像はチェックを外してください）')
            status.setToolTip('\n'.join(errors))

    def chosen():
        return [items.item(i).data(Qt.ItemDataRole.UserRole) for i in range(items.count())
                if items.item(i).checkState() == Qt.CheckState.Checked]

    def write(register):
        if busy:
            return
        selected = chosen()
        if not selected:
            return error_dialog(dlg, '背表紙作成', '保存する画像をチェックしてください。', show=True)
        directory = None
        overwrite = False
        if register:
            if gui.current_db.new_api is not db:
                return error_dialog(dlg, '背表紙作成', 'ライブラリが変更されました。', show=True)
            if any(existing(db, bid) for bid in selected):
                overwrite = question_dialog(dlg, '既存の背表紙', '登録済みの背表紙も上書きしますか？「いいえ」なら既存画像をスキップします。')
        else:
            directory = QFileDialog.getExistingDirectory(dlg, '保存先を選択')
            if not directory:
                return
        done = 0
        report = list(errors)
        for bid in selected:
            key, label, path = records[bid]
            try:
                if register:
                    if gui.current_db.new_api is not db or identity(db, bid) != key or db.format_abspath(bid, 'CBZ') != path:
                        raise ValueError('書籍が変更されました')
                    if existing(db, bid) and not overwrite:
                        report.append(f'{label}: 登録済みのためスキップ')
                        continue
                    added = db.add_extra_files(bid, {SPINE: BytesIO(results[bid])}, replace=overwrite, auto_rename=False)
                    if not added.get(SPINE):
                        raise ValueError('登録できませんでした')
                else:
                    stem = sanitize_file_name(label)[:150] or str(bid)
                    n = 0
                    while True:
                        dest = Path(directory) / (stem + (f'_{n}' if n else '') + '.jpg')
                        try:
                            with dest.open('xb') as stream:
                                stream.write(results[bid])
                            break
                        except FileExistsError:
                            n += 1
                done += 1
            except Exception as exc:
                report.append(f'{label}: {exc}')
        if register and done:
            refresh_shelf(gui)
        info_dialog(dlg, '背表紙作成結果', f'{done}/{len(selected)}冊を保存しました。', det_msg='\n'.join(report), show=True)

    origin.currentIndexChanged.connect(reset)
    left.valueChanged.connect(reset)
    right.valueChanged.connect(reset)
    reference.currentIndexChanged.connect(reset)
    swap.clicked.connect(swap_pages)
    load.clicked.connect(load_ref)
    batch.clicked.connect(refresh_batch)
    save.clicked.connect(lambda: write(True))
    export.clicked.connect(lambda: write(False))
    close.clicked.connect(dlg.reject)
    load_ref()
    dlg.exec()
