"""Edit existing spine images without touching the book format or cover."""
from io import BytesIO
from pathlib import Path

from PIL import Image
from qt.core import (
    Qt, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QComboBox, QSpinBox,
    QPushButton, QColorDialog, QColor, QListWidget, QListWidgetItem,
    QIcon, QSize, QRectF, QPointF, QPainter, QWidget,
)
from calibre.gui2 import error_dialog, info_dialog, question_dialog
from calibre.gui2.actions.spine_manager import SPINE, selected, identity, refresh_shelf
from calibre.gui2.actions.spine_from_pages import pixmap, sample_color

BACKUP = 'data/spine-before-padding.jpg'


def read_extra(db, bid, relpath):
    for f in db.list_extra_files(bid, pattern=relpath):
        if f.relpath == relpath:
            if f.stat_result.st_size > 128 * 1024 * 1024:
                raise ValueError('画像が大きすぎます')
            return Path(f.file_path).read_bytes()
    return None


def decode(blob):
    with Image.open(BytesIO(blob)) as im:
        return im.convert('RGB')


def adjust(im, left, right, lc, rc):
    """Signed pixel margins: negative trims, positive adds; never rescale."""
    a, b = max(0, -left), im.width-max(0, -right)
    if b <= a:
        raise ValueError('削除する余白が画像の幅を超えています')
    l, r = max(0, left), max(0, right)
    w = b-a+l+r
    if w*im.height > 100_000_000:
        raise ValueError('画像が大きすぎます')
    out = Image.new('RGB', (w, im.height), lc)
    out.paste(im.crop((a, 0, b, im.height)), (l, 0))
    if r:
        out.paste(rc, (w-r, 0, w, im.height))
    return out


def match_margins(im, reference, left_share=50):
    """Match reference width/height to the nearest whole output pixel."""
    target = max(1, (2 * reference.width * im.height + reference.height) // (2 * reference.height))
    extra = target - im.width
    if extra < 0:
        raise ValueError('基準巻より太いためスキップ（手動モードで調整可能）')
    left = (extra * left_share + 50) // 100
    return left, extra - left


class Preview(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setMinimumSize(240, 300)
        self.im = self.pix = self.picker = self.start = None
        self.zoom = 1.0
        self.pan = QPointF()

    def set_image(self, im):
        self.im = im
        self.pix = pixmap(im, (6000, 6000)) if im is not None else None
        self.update()

    def reset_view(self):
        self.zoom = 1.0
        self.pan = QPointF()
        self.update()

    def target(self):
        if self.im is None:
            return QRectF()
        s = min(self.width()/self.im.width, self.height()/self.im.height)*self.zoom
        w, h = self.im.width*s, self.im.height*s
        return QRectF((self.width()-w)/2+self.pan.x(), (self.height()-h)/2+self.pan.y(), w, h)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#555555'))
        if self.pix is not None:
            p.drawPixmap(self.target(), self.pix, QRectF(self.pix.rect()))

    def mousePressEvent(self, ev):
        if self.im is None:
            return
        if ev.button() == Qt.MouseButton.RightButton:
            self.start = ev.position()
            self.old_pan = QPointF(self.pan)
        elif ev.button() == Qt.MouseButton.LeftButton and self.picker:
            rect = self.target()
            pos = ev.position()
            if rect.contains(pos):
                x = int((pos.x()-rect.left())/rect.width()*self.im.width)
                y = int((pos.y()-rect.top())/rect.height()*self.im.height)
                self.picker(sample_color(self.im, x, y))

    def mouseMoveEvent(self, ev):
        if self.start is not None:
            self.pan = self.old_pan + ev.position()-self.start
            self.update()

    def mouseReleaseEvent(self, ev):
        if ev.button() == Qt.MouseButton.RightButton:
            self.start = None

    def wheelEvent(self, ev):
        if self.im is None or not ev.angleDelta().y():
            return
        pos = ev.position()
        old = self.target()
        fx, fy = (pos.x()-old.left())/old.width(), (pos.y()-old.top())/old.height()
        self.zoom = min(20., max(1., self.zoom*1.25**(ev.angleDelta().y()/120)))
        if self.zoom == 1.:
            self.pan = QPointF()
        else:
            new = self.target()
            self.pan += pos-QPointF(new.left()+fx*new.width(), new.top()+fy*new.height())
        self.update()
        ev.accept()


def edit_padding(action):
    gui = action.gui
    db, ids = selected(action)
    records, errors = {}, []
    for bid in ids:
        try:
            blob = read_extra(db, bid, SPINE)
            if blob is None:
                raise ValueError('背表紙未登録')
            key = identity(db, bid)
            title, _, series, idx = key
            label = f'{series} {idx:g}' if series and idx is not None else title
            records[bid] = (key, label, blob, decode(blob))
        except Exception as exc:
            errors.append(f'ID {bid}: {exc}')
    if not records:
        return error_dialog(gui, '背表紙の余白を編集', '登録済みの背表紙がありません。', det_msg='\n'.join(errors), show=True)
    dlg = QDialog(gui)
    dlg.setWindowTitle('背表紙の余白を編集')
    dlg.resize(950, 780)
    layout = QVBoxLayout(dlg)
    layout.addWidget(QLabel('正のpxで余白追加、負のpxで左右を切り取ります。元画像は拡縮しません。'))
    row = QHBoxLayout()
    ref = QComboBox()
    for bid, (_, label, _, _) in records.items():
        ref.addItem(label, bid)
    row.addWidget(QLabel('基準書籍'))
    row.addWidget(ref, 1)
    spins = [QSpinBox(), QSpinBox()]
    colors = [(255,255,255), (255,255,255)]
    color_btns, pick_btns = [], []
    for i, side in enumerate(('左','右')):
        row.addWidget(QLabel(side+'余白'))
        spins[i].setRange(-4000, 4000)
        spins[i].setSuffix(' px')
        row.addWidget(spins[i])
        color_btns.append(QPushButton())
        pick_btns.append(QPushButton(side+'スポイト'))
        row.addWidget(color_btns[-1])
        row.addWidget(pick_btns[-1])
    layout.addLayout(row)
    mode_row = QHBoxLayout()
    mode = QComboBox()
    mode.addItems(['手動で余白指定', '基準書籍と同じ比率に合わせる'])
    mode_row.addWidget(QLabel('編集方法'))
    mode_row.addWidget(mode, 1)
    mode_row.addWidget(QLabel('自動余白の左側配分'))
    share = QSpinBox()
    share.setRange(0, 100)
    share.setValue(50)
    share.setSuffix(' %')
    share.setToolTip('50%: 中央寄せ、100%: 左のみ、0%: 右のみ。合計幅は一定です。')
    mode_row.addWidget(share)
    layout.addLayout(mode_row)
    layout.addWidget(QLabel('画像クリックで色取得（5×5px平均）。ホイールで拡大、右ドラッグで移動。'))
    area = QHBoxLayout()
    original, preview = Preview(dlg), Preview(dlg)
    for label, view in (('編集前', original), ('編集後', preview)):
        col = QVBoxLayout()
        col.addWidget(QLabel(label))
        col.addWidget(view, 1)
        area.addLayout(col, 1)
    layout.addLayout(area, 3)
    reset = QPushButton('拡大・表示位置リセット')
    layout.addWidget(reset)
    status = QLabel()
    layout.addWidget(status)
    items = QListWidget()
    items.setViewMode(QListWidget.ViewMode.IconMode)
    items.setIconSize(QSize(65, 180))
    items.setGridSize(QSize(145, 225))
    items.setResizeMode(QListWidget.ResizeMode.Adjust)
    layout.addWidget(items, 2)
    buttons = QHBoxLayout()
    save = QPushButton('チェックした背表紙を更新')
    restore = QPushButton('編集前の画像に復元')
    maximize = QPushButton('最大化')
    close = QPushButton('閉じる')
    for button in (save, restore, maximize, close):
        buttons.addWidget(button)
    layout.addLayout(buttons)
    results = {}
    selection = {}

    def cancel_picker():
        original.picker = preview.picker = None
        original.unsetCursor()
        preview.unsetCursor()
        for i, button in enumerate(pick_btns):
            button.setText(('左','右')[i]+'スポイト')

    def refresh(*args):
        ref_im = records[ref.currentData()][3]
        original.set_image(ref_im)
        selection.update({items.item(i).data(Qt.ItemDataRole.UserRole): items.item(i).checkState()
                          for i in range(items.count()) if items.item(i).flags() & Qt.ItemFlag.ItemIsUserCheckable})
        automatic = mode.currentIndex() == 1
        share.setEnabled(automatic)
        for spin in spins:
            spin.setEnabled(not automatic)
        items.clear()
        results.clear()
        preview.set_image(None)
        failures = list(errors)
        skipped = 0
        for bid, (_, label, blob, im) in records.items():
            try:
                if automatic:
                    try:
                        l,r = match_margins(im, ref_im, share.value())
                    except ValueError as exc:
                        skipped += 1
                        failures.append(f'{label}: {exc}')
                        item = QListWidgetItem(QIcon(pixmap(im, (65,180))), f'{label}\n太すぎるためスキップ')
                        item.setData(Qt.ItemDataRole.UserRole, bid)
                        item.setToolTip(str(exc))
                        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                        items.addItem(item)
                        continue
                else:
                    l,r = [round(spin.value()*im.height/ref_im.height) for spin in spins]
                out = adjust(im, l, r, *colors)
                if l or r:
                    buf = BytesIO()
                    out.save(buf, 'JPEG', quality=100, subsampling=0)
                    results[bid] = buf.getvalue()
                else:
                    results[bid] = blob
                if bid == ref.currentData():
                    preview.set_image(out)
                text = f'{label}\n{im.width}→{out.width}px / 高さ{im.height}px' if automatic else label
                item = QListWidgetItem(QIcon(pixmap(out, (65,180))), text)
                item.setData(Qt.ItemDataRole.UserRole, bid)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(selection.get(bid, Qt.CheckState.Checked))
                item.setToolTip(f'左 {l:+d}px / 右 {r:+d}px')
                items.addItem(item)
            except Exception as exc:
                failures.append(f'{label}: {exc}')
        save.setEnabled(any(blob != records[bid][2] for bid, blob in results.items()))
        if automatic:
            status.setText(f'基準 {ref_im.width}×{ref_im.height}px（幅/高さ {ref_im.width/ref_im.height:.5f}）・太すぎる巻 {skipped}冊スキップ・その他エラー {len(failures)-skipped}件')
        else:
            status.setText(f'{len(results)}/{len(ids)}冊プレビュー・エラー{len(failures)}件。余白は高さ比率で適用。')
        status.setToolTip('\n'.join(failures))

    def set_color(i, rgb):
        colors[i] = tuple(rgb)
        c = QColor(*rgb)
        color_btns[i].setText(c.name().upper())
        color_btns[i].setStyleSheet(f'background-color:{c.name()};color:{"black" if c.lightness()>128 else "white"}')
        cancel_picker()
        refresh()

    def choose(i):
        cancel_picker()
        c = QColorDialog.getColor(QColor(*colors[i]), dlg, '余白色')
        if c.isValid():
            set_color(i, (c.red(), c.green(), c.blue()))

    def pick(i):
        cancel_picker()
        original.picker = preview.picker = lambda rgb: set_color(i, rgb)
        original.setCursor(Qt.CursorShape.CrossCursor)
        preview.setCursor(Qt.CursorShape.CrossCursor)
        pick_btns[i].setText('画像をクリック')

    def checked_ids():
        return [items.item(i).data(Qt.ItemDataRole.UserRole) for i in range(items.count())
                if items.item(i).flags() & Qt.ItemFlag.ItemIsUserCheckable and items.item(i).checkState() == Qt.CheckState.Checked]

    def write(restoring=False):
        targets = checked_ids()
        if not targets:
            return error_dialog(dlg, '背表紙', '対象をチェックしてください。', show=True)
        msg = '最初の余白編集前の画像に復元しますか？' if restoring else 'チェックした背表紙を更新しますか？'
        if not question_dialog(dlg, '背表紙', msg):
            return
        done = 0
        failures = []
        for bid in targets:
            key, label, old, _ = records[bid]
            try:
                if gui.current_db.new_api is not db or identity(db, bid) != key or read_extra(db,bid,SPINE) != old:
                    raise ValueError('書籍または背表紙が変更されました')
                backup = read_extra(db,bid,BACKUP)
                if restoring:
                    if backup is None:
                        raise ValueError('復元用画像なし')
                    data = backup
                else:
                    data = results[bid]
                    if data == old:
                        continue
                    if backup is None and not db.add_extra_files(bid,{BACKUP:BytesIO(old)},replace=False,auto_rename=False).get(BACKUP):
                        raise ValueError('復元用画像の保存に失敗')
                new_im = decode(data)
                if not db.add_extra_files(bid,{SPINE:BytesIO(data)},replace=True,auto_rename=False).get(SPINE):
                    raise ValueError('保存失敗')
                records[bid] = (key,label,data,new_im)
                done += 1
            except Exception as exc:
                failures.append(f'{label}: {exc}')
        if done:
            refresh_shelf(gui)
            for spin in spins:
                spin.blockSignals(True)
                spin.setValue(0)
                spin.blockSignals(False)
            refresh()
        info_dialog(dlg, '背表紙', f'{done}冊を{"復元" if restoring else "更新"}しました。', det_msg='\n'.join(failures), show=True)

    for i in range(2):
        color_btns[i].clicked.connect(lambda checked=False,i=i: choose(i))
        pick_btns[i].clicked.connect(lambda checked=False,i=i: pick(i))
        spins[i].valueChanged.connect(refresh)
        set_color(i,colors[i])
    ref.currentIndexChanged.connect(refresh)
    mode.currentIndexChanged.connect(refresh)
    share.valueChanged.connect(refresh)
    reset.clicked.connect(lambda: (original.reset_view(),preview.reset_view()))
    save.clicked.connect(lambda: write(False))
    restore.clicked.connect(lambda: write(True))
    def toggle():
        if dlg.isMaximized():
            dlg.showNormal()
        else:
            dlg.showMaximized()
        maximize.setText('元に戻す' if dlg.isMaximized() else '最大化')
    maximize.clicked.connect(toggle)
    close.clicked.connect(dlg.reject)
    refresh()
    dlg.exec()
