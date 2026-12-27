"""Join CBZ cover pages and extract spines at their original resolution."""
import zipfile
from io import BytesIO
from pathlib import Path

from qt.core import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QSpinBox, QPushButton,
    QVBoxLayout, QListWidget, QListWidgetItem, QPixmap, QIcon, QSize,
    Qt, QWidget, QPainter, QColor, QPen, QRectF, QPointF, QProgressDialog,
    QFileDialog, QApplication, QColorDialog,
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


def add_padding(im, padding):
    from PIL import Image
    left, right, left_color, right_color = padding
    l, r = round(left * im.height), round(right * im.height)
    if not (l or r):
        return im
    out = Image.new('RGB', (im.width + l + r, im.height), left_color)
    out.paste(im, (l, 0))
    if r:
        out.paste(right_color, (l + im.width, 0, out.width, out.height))
    return out


def sample_color(im, x, y):
    x = max(0, min(im.width - 1, x))
    y = max(0, min(im.height - 1, y))
    pixels = list(im.crop((max(0, x-2), max(0, y-2),
                           min(im.width, x+3), min(im.height, y+3))).getdata())
    return tuple(round(sum(p[c] for p in pixels)/len(pixels)) for c in range(3))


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
        self.setMouseTracking(True)
        self.changed = changed
        self.image = self.pix = self.start = None
        self.seam = 0
        self.bounds = (-0.035, 0, 0.035, 1)
        self.zoom = 1.0
        self.pan = QPointF()
        self.drag_mode = None
        self.pick_color = None

    def reset_zoom(self):
        self.zoom = 1.0
        self.pan = QPointF()
        self.update()

    def set_image(self, im, seam, bounds=None):
        self.image, self.seam = im, seam
        self.pix = pixmap(im, (6000, 6000))
        self.bounds = bounds if bounds is not None else (-0.035, 0, 0.035, 1)
        self.start = self.drag_mode = None
        self.reset_zoom()

    def target(self):
        if self.image is None:
            return QRectF()
        scale = min(self.width()/self.image.width, self.height()/self.image.height) * self.zoom
        w, h = self.image.width*scale, self.image.height*scale
        return QRectF((self.width()-w)/2+self.pan.x(), (self.height()-h)/2+self.pan.y(), w, h)

    def crop_rect(self):
        rect = self.target()
        h = rect.height()
        x = rect.left() + self.seam/self.image.height*h
        l,t,r,b = self.bounds
        return QRectF(x+l*h, rect.top()+t*h, (r-l)*h, (b-t)*h)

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
        p.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        box = self.crop_rect()
        p.setPen(QPen(QColor('#ffcc00'), 2))
        p.drawRect(box)
        for point in (box.topLeft(), box.topRight(), box.bottomLeft(), box.bottomRight()):
            p.fillRect(QRectF(point.x()-3, point.y()-3, 6, 6), QColor('#ffcc00'))

    def coordinate(self, pos):
        rect = self.target()
        h = rect.height()
        x = min(rect.right(), max(rect.left(), pos.x()))
        y = min(rect.bottom(), max(rect.top(), pos.y()))
        return ((x-rect.left())/h-self.seam/self.image.height, (y-rect.top())/h)

    def hit(self, pos):
        box = self.crop_rect()
        x,y = pos.x(), pos.y()
        tol = 7
        if not box.adjusted(-tol,-tol,tol,tol).contains(pos):
            return 'new'
        horizontal = ''
        vertical = ''
        if min(abs(x-box.left()), abs(x-box.right())) <= tol:
            horizontal = 'l' if abs(x-box.left()) <= abs(x-box.right()) else 'r'
        if min(abs(y-box.top()), abs(y-box.bottom())) <= tol:
            vertical = 't' if abs(y-box.top()) <= abs(y-box.bottom()) else 'b'
        return horizontal+vertical or 'move'

    def mousePressEvent(self, ev):
        if self.image is None:
            return
        if self.pick_color is not None and ev.button() == Qt.MouseButton.LeftButton:
            rect = self.target()
            pos = ev.position()
            if rect.contains(pos):
                x = int((pos.x()-rect.left())/rect.width()*self.image.width)
                y = int((pos.y()-rect.top())/rect.height()*self.image.height)
                self.pick_color(sample_color(self.image, x, y))
            return
        if ev.button() == Qt.MouseButton.RightButton:
            self.drag_mode = 'pan'
            self.start = ev.position()
            self.original_pan = QPointF(self.pan)
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif ev.button() == Qt.MouseButton.LeftButton:
            self.drag_mode = self.hit(ev.position())
            self.start = ev.position()
            self.original_bounds = tuple(self.bounds)

    def mouseMoveEvent(self, ev):
        if self.image is None:
            return
        pos = ev.position()
        if self.start is None:
            if self.pick_color is not None:
                self.setCursor(Qt.CursorShape.CrossCursor)
                return
            mode = self.hit(pos)
            cursors = {'l': Qt.CursorShape.SizeHorCursor, 'r': Qt.CursorShape.SizeHorCursor,
                       't': Qt.CursorShape.SizeVerCursor, 'b': Qt.CursorShape.SizeVerCursor,
                       'lt': Qt.CursorShape.SizeFDiagCursor, 'rb': Qt.CursorShape.SizeFDiagCursor,
                       'rt': Qt.CursorShape.SizeBDiagCursor, 'lb': Qt.CursorShape.SizeBDiagCursor,
                       'move': Qt.CursorShape.SizeAllCursor}
            self.setCursor(cursors.get(mode, Qt.CursorShape.CrossCursor))
            return
        delta = pos-self.start
        if self.drag_mode == 'pan':
            self.pan = self.original_pan+delta
            self.update()
            return
        if abs(delta.x())+abs(delta.y()) < 2 and self.bounds == self.original_bounds:
            return
        h = self.target().height()
        dx,dy = delta.x()/h,delta.y()/h
        l,t,r,b = self.original_bounds
        lo = -self.seam/self.image.height
        hi = (self.image.width-self.seam)/self.image.height
        eps = 1/self.image.height
        mode = self.drag_mode
        if mode == 'new':
            a,c = self.coordinate(self.start)
            x,y = self.coordinate(pos)
            if abs(x-a)<eps or abs(y-c)<eps:
                return
            l,t,r,b = min(a,x),min(c,y),max(a,x),max(c,y)
        elif mode == 'move':
            dx = min(hi-r,max(lo-l,dx))
            dy = min(1-b,max(-t,dy))
            l,r,t,b = l+dx,r+dx,t+dy,b+dy
        else:
            if 'l' in mode:
                l = max(lo,min(r-eps,l+dx))
            if 'r' in mode:
                r = min(hi,max(l+eps,r+dx))
            if 't' in mode:
                t = max(0,min(b-eps,t+dy))
            if 'b' in mode:
                b = min(1,max(t+eps,b+dy))
        self.bounds = (l,t,r,b)
        self.update()

    def mouseReleaseEvent(self, ev):
        if self.start is None:
            return
        mode = self.drag_mode
        if ev.button() != (Qt.MouseButton.RightButton if mode == 'pan' else Qt.MouseButton.LeftButton):
            return
        self.mouseMoveEvent(ev)
        self.start = self.drag_mode = None
        self.unsetCursor()
        if mode != 'pan' and self.bounds != self.original_bounds:
            self.changed()

    def wheelEvent(self, ev):
        if self.image is None or not ev.angleDelta().y():
            return
        pos = ev.position()
        old = self.target()
        fx = (pos.x()-old.left())/old.width()
        fy = (pos.y()-old.top())/old.height()
        self.zoom = min(20.0,max(1.0,self.zoom*1.25**(ev.angleDelta().y()/120)))
        if self.zoom == 1.0:
            self.pan = QPointF()
        else:
            new = self.target()
            self.pan += pos-QPointF(new.left()+fx*new.width(),new.top()+fy*new.height())
        self.update()
        ev.accept()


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
    layout.addWidget(QLabel('黄色い枠の辺・角で調整、枠内ドラッグで移動、枠外ドラッグで新規選択。ホイールで拡大縮小、右ドラッグで画像移動。'))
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
    padding_row = QHBoxLayout()
    pad_spins = [QSpinBox(), QSpinBox()]
    colors = [(255, 255, 255), (255, 255, 255)]
    color_buttons = [QPushButton(), QPushButton()]
    pick_buttons = [QPushButton('左スポイト'), QPushButton('右スポイト')]
    for i, side in enumerate(('左', '右')):
        padding_row.addWidget(QLabel(side + '余白'))
        pad_spins[i].setRange(0, 4000)
        pad_spins[i].setSuffix(' px')
        padding_row.addWidget(pad_spins[i])
        padding_row.addWidget(color_buttons[i])
        padding_row.addWidget(pick_buttons[i])
    layout.addLayout(padding_row)
    layout.addWidget(QLabel('余白pxは基準背表紙の高さに対する比率で全冊に適用。左右の色は個別指定。'))
    items = QListWidget()
    items.setViewMode(QListWidget.ViewMode.IconMode)
    items.setIconSize(QSize(55, 180))
    items.setGridSize(QSize(135, 230))
    items.setResizeMode(QListWidget.ResizeMode.Adjust)
    batch = QPushButton('全冊プレビュー')
    save = QPushButton('背表紙として登録')
    export = QPushButton('JPGとして保存')
    maximize = QPushButton('最大化')
    close = QPushButton('閉じる')
    results = {}
    errors = []
    busy = False

    def invalidate_results():
        results.clear()
        items.clear()
        save.setEnabled(False)
        export.setEnabled(False)

    def padding_settings():
        im = crop_spine(canvas.image, canvas.seam, canvas.bounds)
        return (pad_spins[0].value()/im.height, pad_spins[1].value()/im.height,
                colors[0], colors[1])

    def changed(*args):
        invalidate_results()
        if canvas.image is None:
            return
        try:
            im = crop_spine(canvas.image, canvas.seam, canvas.bounds)
            im = add_padding(im, padding_settings())
            crop_preview.setPixmap(pixmap(im, (140, 320)))
            status.setText(f'余白込み: {im.width} × {im.height}px')
            batch.setEnabled(True)
        except Exception as exc:
            crop_preview.clear()
            status.setText(str(exc))
            batch.setEnabled(False)

    canvas = CropCanvas(dlg, changed)

    def cancel_picker():
        canvas.pick_color = None
        canvas.unsetCursor()
        for i, btn in enumerate(pick_buttons):
            btn.setText(('左' if i == 0 else '右') + 'スポイト')

    def set_color(i, rgb):
        colors[i] = tuple(rgb)
        color = QColor(*rgb)
        fg = '#000000' if color.lightness() > 128 else '#ffffff'
        color_buttons[i].setText(color.name().upper())
        color_buttons[i].setStyleSheet(f'background-color: {color.name()}; color: {fg};')
        cancel_picker()
        changed()

    def choose_color(i):
        cancel_picker()
        color = QColorDialog.getColor(QColor(*colors[i]), dlg, '余白色')
        if color.isValid():
            set_color(i, (color.red(), color.green(), color.blue()))

    def start_picker(i):
        cancel_picker()
        if canvas.image is None:
            return
        canvas.pick_color = lambda rgb: set_color(i, rgb)
        pick_buttons[i].setText('画像をクリック')
        canvas.setCursor(Qt.CursorShape.CrossCursor)
        status.setText('結合画像上の色をクリックしてください（周囲5×5pxの平均色）')

    for i in range(2):
        set_color(i, colors[i])
        color_buttons[i].clicked.connect(lambda checked=False, i=i: choose_color(i))
        pick_buttons[i].clicked.connect(lambda checked=False, i=i: start_picker(i))
        pad_spins[i].valueChanged.connect(changed)
    reset_zoom = QPushButton('拡大率・表示位置をリセット')
    reset_zoom.clicked.connect(canvas.reset_zoom)
    layout.addWidget(reset_zoom)
    area = QHBoxLayout()
    area.addWidget(canvas, 1)
    area.addWidget(crop_preview)
    layout.addLayout(area, 3)
    layout.addWidget(status)
    layout.addWidget(batch)
    layout.addWidget(items, 2)
    bottom = QHBoxLayout()
    for btn in (save, export, maximize, close):
        bottom.addWidget(btn)
    layout.addLayout(bottom)
    controls = (origin, left, right, swap, reference, load, batch, save, export, close, canvas, items, reset_zoom, maximize, *pad_spins, *color_buttons, *pick_buttons)
    save.setEnabled(False)
    export.setEnabled(False)
    batch.setEnabled(False)

    def reset(*args):
        cancel_picker()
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
        cancel_picker()
        try:
            padding = padding_settings()
        except Exception as exc:
            return error_dialog(dlg, '余白設定', str(exc), show=True)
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
                    spine = add_padding(crop_spine(im, seam, bounds), padding)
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
    def toggle_maximize():
        if dlg.isMaximized():
            dlg.showNormal()
        else:
            dlg.showMaximized()
        maximize.setText('元のサイズに戻す' if dlg.isMaximized() else '最大化')

    maximize.clicked.connect(toggle_maximize)
    close.clicked.connect(dlg.reject)
    load_ref()
    dlg.exec()
