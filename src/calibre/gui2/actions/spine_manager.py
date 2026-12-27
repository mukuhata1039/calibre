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
