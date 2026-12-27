"""Manage spine images independently of covers and book formats."""

from collections import defaultdict
from io import BytesIO
from pathlib import Path
from threading import Event, Thread

from qt.core import QFileDialog, QProgressDialog, QTimer

from calibre.gui2 import Dispatcher, error_dialog, info_dialog, question_dialog

SPINE = 'data/spine.jpg'


def existing(db, book_id):
    return any(x.relpath == SPINE for x in db.list_extra_files(book_id))


def identity(db, book_id):
    return tuple(db.field_for(key, book_id) for key in ('title', 'authors', 'series', 'series_index'))


def refresh_shelf(gui):
    from calibre.gui2.library.bookshelf_view import BookshelfView
    for view in gui.findChildren(BookshelfView):
        view.invalidate(clear_spine_width_cache=True)


def selected(action):
    gui = action.gui
    return gui.current_db.new_api, tuple(gui.library_view.get_selected_ids())


def mapping_key(key):
    import json
    return json.dumps([key[2] or key[0], list(key[1] or ())], ensure_ascii=False)


def fetch_spines(action):
    from calibre.ebooks.metadata.sources.ebookjapan_spine import (
        Client, SPINES, collect_complete, find_seed, jpeg_size, explicit_seed,
    )

    gui = action.gui
    if getattr(action, '_spine_task', None) is not None:
        return
    db, ids = selected(action)
    if not ids:
        return error_dialog(gui, '背表紙', '書籍を選択してください。', show=True)
    mappings = db.pref('ebookjapan_spine_mappings', {}) or {}
    groups = defaultdict(list)
    results = []
    for book_id in ids:
        try:
            if existing(db, book_id):
                results.append((book_id, '取得済み'))
                continue
            key = identity(db, book_id)
            title, authors, series, index = key
            mapped = mappings.get(mapping_key(key))
            if not mapped and (not series or not authors or len(authors) != 1 or index is None):
                results.append((book_id, 'シリーズ名・単一著者・巻数が必要'))
                continue
            index = index if index is not None else 1
            vol = int(index)
            if vol != index or vol < 1:
                results.append((book_id, '整数の巻数ではない'))
                continue
            groups[(series or title, authors[0] if authors else '', mapped or '')].append((book_id, key, vol))
        except Exception as exc:
            results.append((book_id, str(exc)))

    cancel = Event()
    dialog = QProgressDialog('背表紙を取得しています…', 'キャンセル', 0, len(ids), gui)
    dialog.setWindowTitle('背表紙を取得')
    dialog.setAutoClose(False)
    dialog.setAutoReset(False)
    dialog.setMinimumDuration(0)
    dialog.canceled.connect(cancel.set)

    def progress(label, count):
        if not cancel.is_set():
            dialog.setLabelText(label)
            dialog.setValue(count)

    def finish(downloaded, report):
        try:
            # QProgressDialog.close() can emit canceled even on normal completion.
            was_cancelled = cancel.is_set()
            dialog.blockSignals(True)
            dialog.hide()
            dialog.deleteLater()
            saved = 0
            for book_id, key, blob in downloaded:
                if was_cancelled:
                    report.append((book_id, 'キャンセル'))
                    continue
                try:
                    if gui.current_db.new_api is not db:
                        report.append((book_id, 'ライブラリ変更のため保存中止'))
                        continue
                    if identity(db, book_id) != key:
                        report.append((book_id, 'メタデータ変更のため保存中止'))
                        continue
                    if existing(db, book_id):
                        report.append((book_id, '取得済み'))
                        continue
                    added = db.add_extra_files(book_id, {SPINE: BytesIO(blob)}, replace=False, auto_rename=False)
                    if added.get(SPINE):
                        saved += 1
                        report.append((book_id, '保存成功'))
                    else:
                        report.append((book_id, '保存できませんでした'))
                except Exception as exc:
                    report.append((book_id, str(exc)))
            if saved:
                refresh_shelf(gui)
            details = '\n'.join(f'ID {i}: {message}' for i, message in report)
            info_dialog(gui, '背表紙取得結果',
                        f'{len(ids)}冊中 {saved}冊を新規保存しました。',
                        det_msg=details, show=True)
        finally:
            action._spine_task = None

    update = Dispatcher(progress, parent=action)
    done = Dispatcher(finish, parent=action)

    class Cancelled(Exception):
        pass

    class CancellableClient(Client):
        def get(self, url, limit=4_000_000):
            if cancel.is_set():
                raise Cancelled()
            pause = self.interval - (__import__('time').monotonic() - self.last_request)
            if pause > 0 and cancel.wait(pause):
                raise Cancelled()
            if cancel.is_set():
                raise Cancelled()
            return super().get(url, limit)

    def worker():
        downloaded = []
        report = list(results)
        count = len(report)
        client = CancellableClient()
        try:
            for (series, author, mapped), books in groups.items():
                if cancel.is_set():
                    break
                update(f'{series} を検索しています…', count)
                try:
                    if mapped:
                        code, data, _, remote_title, remote_author = explicit_seed(client, mapped)
                    else:
                        code, data = find_seed(client, series, author)
                        remote_title, remote_author = series, author
                    volumes = collect_complete(client, remote_title, remote_author, code, data)
                except Cancelled:
                    break
                except Exception as exc:
                    report.extend((i, f'検索・照合失敗: {exc}') for i, _, _ in books)
                    count += len(books)
                    continue
                images = {}
                for book_id, key, vol in books:
                    if cancel.is_set():
                        break
                    update(f'{series} {vol}巻', count)
                    try:
                        item = volumes.get(vol)
                        if item is None:
                            raise ValueError('巻数の一致する商品がありません')
                        if vol not in images:
                            blob = client.get(SPINES + item['imageFileName'], limit=2_000_000)
                            size = jpeg_size(blob)
                            if not size or size[0] < 1 or size[1] < size[0] * 3:
                                raise ValueError('背表紙として有効な縦長JPEGではありません')
                            images[vol] = blob
                        downloaded.append((book_id, key, images[vol]))
                    except Cancelled:
                        break
                    except Exception as exc:
                        report.append((book_id, str(exc)))
                    count += 1
        finally:
            accounted = {i for i, _ in report} | {i for i, _, _ in downloaded}
            report.extend((i, 'キャンセルまたは未処理') for i in ids if i not in accounted)
            done(downloaded, report)

    thread = Thread(target=worker, name='ebookjapan-spines', daemon=True)
    action._spine_task = (dialog, cancel, update, done, thread)
    dialog.show()
    thread.start()


def set_spine(action):
    from calibre.ebooks.metadata.sources.ebookjapan_spine import jpeg_size

    gui = action.gui
    db, ids = selected(action)
    if len(ids) != 1:
        return error_dialog(gui, '背表紙', '手動設定する書籍を1冊選んでください。', show=True)
    path, _ = QFileDialog.getOpenFileName(gui, '背表紙のJPEGを選択', '', 'JPEG (*.jpg *.jpeg)')
    if not path:
        return
    try:
        blob = Path(path).read_bytes()
        if not jpeg_size(blob):
            raise ValueError('有効なJPEGではありません')
        book_id = ids[0]
        if existing(db, book_id) and not question_dialog(gui, '背表紙', '既存の背表紙を置き換えますか？'):
            return
        if gui.current_db.new_api is not db:
            raise ValueError('ライブラリが変更されました')
        if not db.add_extra_files(book_id, {SPINE: BytesIO(blob)}, replace=True, auto_rename=False).get(SPINE):
            raise ValueError('保存に失敗しました')
        refresh_shelf(gui)
        info_dialog(gui, '背表紙', '背表紙を保存しました。', show=True)
    except Exception as exc:
        error_dialog(gui, '背表紙', str(exc), show=True)


def delete_spines(action):
    gui = action.gui
    db, ids = selected(action)
    if not ids:
        return
    if not question_dialog(gui, '背表紙を削除', f'選択した{len(ids)}冊の背表紙だけを削除しますか？'):
        return
    failures = []
    count = 0
    for book_id in ids:
        try:
            if gui.current_db.new_api is not db:
                raise ValueError('ライブラリが変更されました')
            if existing(db, book_id):
                result = db.remove_extra_files(book_id, [SPINE], permanent=False)
                if result.get(SPINE):
                    raise result[SPINE]
                count += 1
        except Exception as exc:
            failures.append(f'ID {book_id}: {exc}')
    if count:
        refresh_shelf(gui)
    info_dialog(gui, '背表紙', f'{count}冊の背表紙を削除しました。',
                det_msg='\n'.join(failures), show=True)


def resolve_spines(action):
    """Explicit selection and preview, with no writes until Save is pressed."""
    from qt.core import (
        QCheckBox, QComboBox, QDialog, QDialogButtonBox, QGridLayout,
        QHBoxLayout, QLabel, QLineEdit, QPixmap, QPushButton, QScrollArea,
        QVBoxLayout, QWidget, Qt,
    )
    from calibre.ebooks.metadata.sources.ebookjapan_spine import (
        Client, SPINES, collect_complete, explicit_seed, jpeg_size, search_candidates,
    )
    gui = action.gui
    if getattr(action, '_spine_task', None) is not None:
        return
    db, ids = selected(action)
    if not ids:
        return error_dialog(gui, '背表紙', '書籍を選択してください。', show=True)
    keys = {i: identity(db, i) for i in ids}
    if len({mapping_key(k) for k in keys.values()}) != 1:
        return error_dialog(gui, '背表紙', '同じシリーズの書籍だけを選択してください。', show=True)

    class Resolver(QDialog):
        def __init__(self):
            super().__init__(gui)
            self.setWindowTitle('背表紙を検索・指定')
            self.resize(850, 700)
            self.client = Client()
            self.busy = False
            self.volumes = {}
            self.remote_sid = ''
            self.images = {}
            self.combos = {}
            self.dispatch = Dispatcher(self.completed, parent=self)
            self.callback = None
            layout = QVBoxLayout(self)
            key = keys[ids[0]]
            layout.addWidget(QLabel('作品名を変更して検索するか、ebookjapanの作品・巻のURLを入力してください。'))
            row = QHBoxLayout()
            self.keyword = QLineEdit(key[2] or key[0])
            self.search_button = QPushButton('検索')
            row.addWidget(self.keyword)
            row.addWidget(self.search_button)
            layout.addLayout(row)
            self.candidates = QComboBox()
            layout.addWidget(self.candidates)
            row = QHBoxLayout()
            self.source = QLineEdit()
            self.source.setPlaceholderText('https://ebookjapan.yahoo.co.jp/books/…/')
            self.load_button = QPushButton('巻一覧を取得')
            row.addWidget(self.source)
            row.addWidget(self.load_button)
            layout.addLayout(row)
            self.status = QLabel('検索候補を選ぶかURLを貼り付けてください。')
            self.status.setWordWrap(True)
            layout.addWidget(self.status)
            self.preview_scroll = QScrollArea()
            self.preview_scroll.setWidgetResizable(True)
            self.preview_scroll.setMinimumHeight(210)
            self.preview_widget = QWidget()
            self.preview_layout = QHBoxLayout(self.preview_widget)
            self.preview_scroll.setWidget(self.preview_widget)
            layout.addWidget(self.preview_scroll, 1)
            row = QHBoxLayout()
            self.preview_volume = QComboBox()
            self.preview_button = QPushButton('指定巻をプレビュー')
            self.preview_selected = QPushButton('選択書籍の巻をプレビュー')
            row.addWidget(self.preview_volume)
            row.addWidget(self.preview_button)
            row.addWidget(self.preview_selected)
            layout.addLayout(row)
            self.assign_scroll = QScrollArea()
            self.assign_scroll.setWidgetResizable(True)
            assign = QWidget()
            grid = QGridLayout(assign)
            for n, bid in enumerate(ids):
                k = keys[bid]
                label = QLabel(f'{k[0]}  (巻数: {k[3]})')
                label.setWordWrap(True)
                combo = QComboBox()
                self.combos[bid] = combo
                grid.addWidget(label, n, 0)
                grid.addWidget(combo, n, 1)
            self.assign_scroll.setWidget(assign)
            layout.addWidget(self.assign_scroll, 1)
            self.remember = QCheckBox('このシリーズの紐付けを記憶する（次回はcalibreの巻数で自動取得）')
            self.remember.setChecked(True)
            layout.addWidget(self.remember)
            self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
            self.save_button = self.buttons.button(QDialogButtonBox.StandardButton.Save)
            self.save_button.setText('背表紙を保存')
            layout.addWidget(self.buttons)
            self.search_button.clicked.connect(self.search)
            self.keyword.returnPressed.connect(self.search)
            self.candidates.currentIndexChanged.connect(self.candidate_changed)
            self.load_button.clicked.connect(self.load)
            self.preview_button.clicked.connect(self.preview_one)
            self.preview_selected.clicked.connect(self.preview_many)
            self.buttons.accepted.connect(self.save)
            self.buttons.rejected.connect(self.reject)
            self.controls()

        def controls(self):
            for w in (self.search_button, self.keyword, self.candidates, self.source, self.load_button,
                      self.preview_volume, self.remember, *self.combos.values()):
                w.setEnabled(not self.busy)
            for w in (self.preview_button, self.preview_selected, self.save_button):
                w.setEnabled(not self.busy and bool(self.volumes))
            self.buttons.button(QDialogButtonBox.StandardButton.Cancel).setEnabled(not self.busy)

        def reject(self):
            if not self.busy:
                super().reject()

        def closeEvent(self, ev):
            if self.busy:
                ev.ignore()
            else:
                super().closeEvent(ev)

        def run_job(self, label, job, callback):
            if self.busy:
                return
            self.busy = True
            self.callback = callback
            self.status.setText(label)
            self.controls()
            def worker():
                try:
                    self.dispatch(job(), '')
                except Exception as exc:
                    self.dispatch(None, str(exc))
            Thread(target=worker, name='ebookjapan-spine-resolver', daemon=True).start()

        def completed(self, result, error):
            self.busy = False
            callback, self.callback = self.callback, None
            try:
                if error:
                    self.status.setText('失敗: ' + error)
                elif callback:
                    callback(result)
            except Exception as exc:
                self.status.setText('失敗: ' + str(exc))
            finally:
                self.controls()

        def candidate_changed(self, index):
            sid = self.candidates.currentData()
            if sid:
                self.source.setText('https://ebookjapan.yahoo.co.jp/books/' + sid + '/')

        def search(self):
            keyword = self.keyword.text().strip()
            if not keyword:
                return
            self.run_job('検索中…', lambda: search_candidates(self.client, keyword), self.show_candidates)

        def show_candidates(self, results):
            self.candidates.clear()
            for title, author, sid in results:
                self.candidates.addItem(f'{title} — {author} [ID: {sid}]', sid)
            self.status.setText(f'{len(results)}件。候補を選び「巻一覧を取得」を押してください。候補がなければURLを貼り付けてください。')

        def clear_preview(self):
            while self.preview_layout.count():
                item = self.preview_layout.takeAt(0)
                if widget := item.widget():
                    widget.deleteLater()

        def load(self):
            source = self.source.text().strip()
            if not source:
                return
            self.volumes = {}
            self.remote_sid = ''
            self.images = {}
            self.clear_preview()
            def job():
                code, data, sid, title, author = explicit_seed(self.client, source)
                return sid, title, author, collect_complete(self.client, title, author, code, data)
            self.run_job('巻一覧を取得中…', job, self.loaded)

        def loaded(self, result):
            self.remote_sid, title, author, self.volumes = result
            self.status.setText(f'{title} — {author} / {len(self.volumes)}巻。巻を指定し、保存前にプレビューしてください。')
            self.preview_volume.clear()
            for vol in sorted(self.volumes):
                self.preview_volume.addItem(f'{vol}巻', vol)
            for bid, combo in self.combos.items():
                combo.clear()
                combo.addItem('保存しない', None)
                for vol in sorted(self.volumes):
                    combo.addItem(f'{vol}巻', vol)
                index = keys[bid][3]
                if not keys[bid][2]:
                    index = 1
                idx = combo.findData(index)
                if idx >= 0:
                    combo.setCurrentIndex(idx)

        def chosen(self):
            return {bid: c.currentData() for bid, c in self.combos.items() if c.currentData() is not None}

        def download(self, vols, cached, volumes):
            result = dict(cached)
            for vol in vols:
                if vol in result:
                    continue
                blob = self.client.get(SPINES + volumes[vol]['imageFileName'], limit=2_000_000)
                size = jpeg_size(blob)
                if not size or size[0] < 1 or size[1] < size[0] * 3:
                    raise ValueError(f'{vol}巻: 有効な背表紙JPEGではありません')
                result[vol] = blob
            return result

        def preview_one(self):
            vol = self.preview_volume.currentData()
            if vol is not None:
                self.preview([vol])

        def preview_many(self):
            self.preview(sorted(set(self.chosen().values())))

        def preview(self, vols):
            if not vols:
                return
            cached, volumes = dict(self.images), dict(self.volumes)
            def show(images):
                self.images = images
                self.clear_preview()
                for vol in vols:
                    column = QWidget()
                    box = QVBoxLayout(column)
                    pic = QLabel()
                    pm = QPixmap()
                    if pm.loadFromData(images[vol]):
                        pic.setPixmap(pm.scaledToHeight(300, Qt.TransformationMode.SmoothTransformation))
                    box.addWidget(pic, 0, Qt.AlignmentFlag.AlignHCenter)
                    box.addWidget(QLabel(f'{vol}巻'), 0, Qt.AlignmentFlag.AlignHCenter)
                    self.preview_layout.addWidget(column)
                self.preview_layout.addStretch(1)
                self.status.setText('プレビューです。まだ書籍には保存していません。')
            self.run_job('背表紙を取得中…', lambda: self.download(vols, cached, volumes), show)

        def save(self):
            chosen = self.chosen()
            if not chosen:
                self.status.setText('保存する巻を選択してください。')
                return
            if any(existing(db, bid) for bid in chosen):
                if not question_dialog(self, '背表紙', '取得済みの背表紙も置き換えますか？'):
                    return
            cached, volumes = dict(self.images), dict(self.volumes)
            remember, sid = self.remember.isChecked(), self.remote_sid
            def persist(images):
                if gui.current_db.new_api is not db:
                    raise ValueError('ライブラリが変更されました')
                saved, failures = 0, []
                for bid, vol in chosen.items():
                    try:
                        if identity(db, bid) != keys[bid]:
                            raise ValueError('メタデータが変更されました')
                        if not db.add_extra_files(bid, {SPINE: BytesIO(images[vol])}, replace=True, auto_rename=False).get(SPINE):
                            raise ValueError('保存に失敗しました')
                        saved += 1
                    except Exception as exc:
                        failures.append(f'ID {bid}: {exc}')
                if saved:
                    if remember:
                        mappings = dict(db.pref('ebookjapan_spine_mappings', {}) or {})
                        mappings[mapping_key(keys[ids[0]])] = sid
                        db.set_pref('ebookjapan_spine_mappings', mappings)
                    refresh_shelf(gui)
                info_dialog(self, '背表紙取得結果', f'{len(chosen)}冊中 {saved}冊を保存しました。', det_msg='\\n'.join(failures), show=True)
                if not failures:
                    self.accept()
            self.run_job('保存用の画像を取得中…', lambda: self.download(sorted(set(chosen.values())), cached, volumes), persist)

    dialog = Resolver()
    action._spine_task = dialog
    try:
        dialog.exec()
    finally:
        action._spine_task = None
