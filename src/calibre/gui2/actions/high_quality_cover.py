"""Preview and replace covers using public product images, independently of spines."""
import hashlib
import re
import shutil
import tempfile
import unicodedata
import zipfile
from collections import Counter, defaultdict
from io import BytesIO
from pathlib import Path
from threading import Event, Thread
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

from PIL import Image, ImageOps, ImageChops, ImageStat
from lxml import html
from qt.core import (
    Qt, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QCheckBox, QFileDialog, QScrollArea, QWidget, QGridLayout, QPixmap,
    QLineEdit, QSize, QProgressDialog, QTimer,
)
from calibre.gui2 import Dispatcher, error_dialog, info_dialog, question_dialog
from calibre.gui2.actions.spine_manager import selected, identity, refresh_shelf
from calibre.gui2.actions.extract_comic_pages import archive_pages
from calibre.gui2.actions.spine_import import volume_number, index_number, natural_key
from calibre.ebooks.metadata.sources.ebookjapan_spine import (
    Client, find_seed, collect_complete, split_volume,
)

BW = 'https://bookwalker.jp'
PRODUCT = re.compile(r'/de[0-9a-fA-F-]{36}/?')
LIMIT = 32_000_000


def clean(s):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(s or ''))).casefold()


def title_matches(value, title, volume):
    value = unicodedata.normalize('NFKC', value or '').strip()
    # BOOK WALKER og:title appends the category and author after a separator.
    value = re.split(r'\s+-\s+|\s+\|\s+|：電子書籍|:電子書籍', value, maxsplit=1)[0]
    base, num = split_volume(value)
    if volume is None:
        return clean(value) == clean(title)
    return clean(base) == clean(title) and num == volume or (
        volume == 1 and clean(value) == clean(title))


def bookwalker_links(page, title, volume):
    doc = html.fromstring(page)
    found = {}
    for a in doc.xpath('//a[@href]'):
        url = urlsplit(urljoin(BW, a.get('href')))
        if url.hostname != 'bookwalker.jp' or not PRODUCT.fullmatch(url.path):
            continue
        labels = [a.get('title', ''), a.text_content(), *a.xpath('.//img/@alt'), *a.xpath('.//img/@title')]
        link = BW + url.path.rstrip('/') + '/'
        if any(title_matches(t, title, volume) for t in labels):
            found[link] = True
        else:
            found.setdefault(link, False)
    return sorted(found, key=lambda x: not found[x])[:12]


def image_info(blob):
    if not blob or len(blob) > LIMIT:
        raise ValueError('画像データが空または大きすぎます')
    with Image.open(BytesIO(blob)) as src:
        if src.width * src.height > 60_000_000:
            raise ValueError('画像が大きすぎます')
        im = ImageOps.exif_transpose(src)
        if im.width < 80 or im.height < 100 or not 0.35 <= im.width/im.height <= 1.25:
            raise ValueError('表紙画像として不適切なサイズ')
        im.load()
        return im.size


def same_picture(a, b):
    # Guard against a stale numeric BOOK WALKER image ID returning another book.
    with Image.open(BytesIO(a)) as ia, Image.open(BytesIO(b)) as ib:
        if abs(ia.width/ia.height - ib.width/ib.height) > .12:
            return False
        a = ia.convert('RGB').resize((32, 48), Image.Resampling.LANCZOS)
        b = ib.convert('RGB').resize((32, 48), Image.Resampling.LANCZOS)
        return sum(ImageStat.Stat(ImageChops.difference(a,b)).mean)/3 < 24


def public_bw_url(value):
    u = urlsplit(value)
    return u.scheme == 'https' and u.hostname in ('rimg.bookwalker.jp', 'c.bookwalker.jp') and not u.username and not u.password


def bw_covers(client, title, authors, volume, explicit=''):
    if explicit:
        u = urlsplit(explicit)
        if u.scheme != 'https' or u.hostname != 'bookwalker.jp' or not PRODUCT.fullmatch(u.path):
            raise ValueError('BOOK☆WALKERの巻の商品ページURLを指定してください')
        links = [BW + u.path]
    else:
        query = title + (f' {volume}' if volume is not None else '')
        links = bookwalker_links(client.page(BW + '/search/?word=' + quote(query)), title, volume)
    for link in links:
        doc = html.fromstring(client.page(link))
        meta = {m.get('property') or m.get('name'): m.get('content','') for m in doc.xpath('//meta[@content]')}
        heading = ' '.join(doc.xpath('//h1//text()')).strip()
        og_title = meta.get('og:title','')
        if not any(title_matches(t,title,volume) for t in (heading,og_title)):
            continue
        body = clean(doc.text_content())
        if authors and not all(clean(a) in body or clean(a) in clean(og_title) for a in authors):
            continue
        og = meta.get('og:image','')
        if not public_bw_url(og):
            continue
        base = client.get(og, limit=LIMIT)
        image_info(base)
        yield ('BOOK☆WALKER', link, base)
        part = urlsplit(og).path.split('/')[1]
        urls = []
        if re.fullmatch(r'[0-9a-fA-F]{5,40}', part):
            urls.append(f'https://c.bookwalker.jp/{part}/t_700x780.jpg')
        if re.fullmatch(r'\d{5,12}', part) and int(part[::-1]) > 1:
            urls.append(f'https://c.bookwalker.jp/coverImage_{int(part[::-1])-1}.jpg')
        for url in urls:
            try:
                blob = client.get(url, limit=LIMIT)
                image_info(blob)
                if same_picture(base,blob):
                    yield ('BOOK☆WALKER 大画像', link, blob)
            except Exception:
                pass
        return


def parse_search(value):
    """A plain keyword is not a product URL."""
    value = value.strip()
    if not value:
        return '', '', {}
    if value.startswith(('http://', 'https://')):
        u = urlsplit(value)
        if u.scheme != 'https':
            raise ValueError('HTTPSの商品URLを指定してください')
        if u.hostname in ('www.amazon.co.jp', 'amazon.co.jp'):
            m = re.search(r'/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)', u.path, re.I)
            if not m:
                raise ValueError('Amazonの商品ページURLを指定してください')
            return 'amazon', '', {'amazon_jp': m[1].upper()}
        if u.hostname == 'bookwalker.jp' and PRODUCT.fullmatch(u.path):
            return 'bookwalker', value, {}
        raise ValueError('Amazon.co.jpまたはBOOK☆WALKERの商品URLを指定してください')
    compact = re.sub(r'[\s-]', '', value).upper()
    if re.fullmatch(r'\d{9}[\dX]|\d{13}', compact):
        from calibre.ebooks.metadata import check_isbn
        isbn = check_isbn(compact)
        if not isbn:
            raise ValueError('ISBNのチェック桁が正しくありません')
        return 'amazon', '', {'isbn': isbn}
    return 'keyword', value, {}


def amazon_covers(client, key, identifiers, abort, keyword='', explicit=False):
    """Use an isolated Japanese Amazon metadata source, not global preferences."""
    from time import monotonic
    from io import StringIO
    from calibre.customize.ui import all_metadata_plugins
    from calibre.ebooks.metadata.sources.base import create_log
    from polyglot.queue import Queue, Empty
    title, authors, series, idx = key
    base = keyword or series or title
    query = f'{base} {int(idx)}巻' if series and idx is not None and int(idx)==idx else base
    plugin = next((p for p in all_metadata_plugins() if p.name == 'Amazon.com'), None)
    if plugin is None:
        raise ValueError('Amazonメタデータプラグインが見つかりません')
    source = type(plugin)(None)
    source.testing_domain = 'jp'
    # Do not send US ASINs or unrelated edition identifiers to Amazon Japan.
    ids = {k:v for k,v in identifiers.items() if k in ('isbn','amazon_jp')}
    if keyword and not explicit:
        ids = {}
    queue = Queue()
    stop = Event()
    buf = StringIO()
    log = create_log(buf)
    failure = []
    def identify_worker():
        try:
            source.identify(log, queue, stop, title=query, authors=list(authors or ()),
                            identifiers=ids, timeout=60)
        except Exception as exc:
            failure.append(str(exc))
    worker = Thread(target=identify_worker, daemon=True, name='amazon-jp-cover-identify')
    worker.start()
    matches = []
    deadline = monotonic() + 300
    try:
        while not abort.is_set() and monotonic() < deadline:
            try:
                matches.append(queue.get(timeout=.25))
            except Empty:
                if not worker.is_alive():
                    break
        while True:
            try:
                matches.append(queue.get_nowait())
            except Empty:
                break
    finally:
        stop.set()
    if abort.is_set():
        return
    if not matches:
        reason = ' / '.join(failure) or buf.getvalue().strip()[-1800:]
        if worker.is_alive():
            reason = 'Amazonの検索がタイムアウトしました。' + reason
        raise ValueError(reason or 'Amazon.co.jpで商品が見つかりませんでした')
    seen = set()
    errors = []
    count = 0
    for mi in matches[:10]:
        if abort.is_set():
            return
        ident = mi.get_identifiers()
        asin = ident.get('amazon_jp')
        if not asin:
            continue
        if explicit and ids.get('amazon_jp') and asin != ids['amazon_jp']:
            continue
        url = source.get_cached_cover_url(ident)
        if not url or url in seen:
            continue
        seen.add(url)
        label = 'Amazon.co.jp（要確認）: ' + str(mi.title)
        try:
            u = urlsplit(url)
            if u.scheme != 'https' or u.hostname not in ('m.media-amazon.com','images-na.ssl-images-amazon.com','images-fe.ssl-images-amazon.com','images.amazon.com','images.amazon.co.jp'):
                raise ValueError('未対応の画像配信先: '+str(u.hostname))
            original = re.sub(r'\._[^/]*?_\.(jpe?g|png|webp)$', r'.\1', u.path, flags=re.I)
            link = 'https://www.amazon.co.jp/dp/'+asin
            base_image = client.get(url,limit=LIMIT)
            image_info(base_image)
            yield (label,link,base_image)
            count += 1
            if original != u.path:
                larger = u._replace(path=original,query='',fragment='').geturl()
                try:
                    blob = client.get(larger,limit=LIMIT)
                    image_info(blob)
                    if same_picture(base_image,blob):
                        yield (label+' 大画像',link,blob)
                except Exception:
                    pass
        except Exception as exc:
            errors.append(str(exc))
    if not count:
        raise ValueError('Amazonの商品は見つかりましたが表紙取得に失敗: '+(' / '.join(errors) or buf.getvalue().strip()[-1200:]))

def candidates(client, key, ej_cache, abort, search_value='', identifiers=None, amazon_only=False):
    title, authors, series, idx = key
    mode, value, explicit_ids = parse_search(search_value)
    keyword = value if mode == 'keyword' else ''
    explicit = value if mode == 'bookwalker' else ''
    base = keyword or series or title
    vol = int(idx) if series and idx is not None and int(idx) == idx and idx >= 1 else None
    if series and vol is None:
        raise ValueError('整数のシリーズ番号が必要です')
    found, errors = [], []
    if (identifiers is not None or mode == 'amazon' or amazon_only) and mode != 'bookwalker' and not abort.is_set():
        try:
            found.extend(amazon_covers(client,key,explicit_ids or identifiers or {},abort,keyword,mode=='amazon'))
        except Exception as exc:
            errors.append('Amazon.co.jp: '+str(exc))
    if not amazon_only and mode != 'amazon' and not abort.is_set():
        try:
            found.extend(bw_covers(client,base,authors,vol,explicit))
        except Exception as exc:
            errors.append('BOOK☆WALKER: '+str(exc))
    if not amazon_only and mode not in ('amazon','bookwalker') and series and authors and len(authors)==1 and not abort.is_set():
        try:
            group = (base, authors[0])
            if group not in ej_cache:
                try:
                    code, data = find_seed(client,*group)
                    ej_cache[group] = collect_complete(client,*group,code,data)
                except Exception as exc:
                    ej_cache[group] = str(exc)
            volumes = ej_cache[group]
            if isinstance(volumes,str):
                raise ValueError(volumes)
            item = volumes.get(vol)
            if item:
                url = 'https://cache2-ebookjapan.akamaized.net/contents/thumb/l/' + item['imageFileName']
                found.append(('ebookjapan',url,client.get(url,limit=LIMIT)))
        except Exception as exc:
            errors.append('ebookjapan: '+str(exc))
    result, seen = [], set()
    for source,url,blob in found:
        try:
            w,h = image_info(blob)
            sig = hashlib.sha256(blob).digest()
            if sig not in seen:
                result.append((source,url,w,h,blob))
                seen.add(sig)
        except Exception as exc:
            errors.append(source+': '+str(exc))
    return sorted(result,key=lambda x:x[2]*x[3],reverse=True), errors


def first_page(path):
    with zipfile.ZipFile(path) as z:
        names = archive_pages(z)
        if not names:
            raise ValueError('CBZに画像がありません')
        name = names[0]
        if z.getinfo(name).file_size > LIMIT:
            raise ValueError('先頭画像が大きすぎます')
        blob = z.read(name)
        image_info(blob)
        return name, blob


def encode_like(blob, original):
    with Image.open(BytesIO(original)) as old, Image.open(BytesIO(blob)) as new:
        fmt = old.format
        if fmt not in ('JPEG','PNG','WEBP','GIF','BMP','TIFF'):
            raise ValueError('先頭画像の形式には未対応: '+str(fmt))
        if fmt == new.format and new.mode == 'RGB' and new.getexif().get(274,1)==1:
            return blob
        new = ImageOps.exif_transpose(new)
        out = BytesIO()
        opts = dict(quality=100,subsampling=0) if fmt=='JPEG' else dict(lossless=True) if fmt=='WEBP' else {}
        new.convert('RGB').save(out,fmt,**opts)
        return out.getvalue()


def rebuild_cbz(source, dest, name, replacement):
    # Retain every archive member name and ordering. Only the selected image
    # payload changes; other files are streamed without image decoding.
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(dest,'w',allowZip64=True) as new:
        infos = old.infolist()
        if len({i.filename for i in infos}) != len(infos):
            raise ValueError('ZIP内のファイル名重複のため中止')
        if name not in archive_pages(old) or archive_pages(old)[0] != name:
            raise ValueError('先頭ページが変更されました')
        new.comment = old.comment
        for info in infos:
            if info.flag_bits & 1:
                raise ValueError('暗号化されたZIPは未対応')
            if info.filename == name:
                new.writestr(info,replacement)
            elif info.is_dir():
                new.writestr(info,b'')
            else:
                with old.open(info) as src, new.open(info,'w',force_zip64=True) as dst:
                    shutil.copyfileobj(src,dst,1024*1024)
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(dest) as new:
        if old.namelist()!=new.namelist() or new.read(name)!=replacement:
            raise ValueError('CBZ検証失敗')
        for a,b in zip(old.infolist(),new.infolist()):
            if a.filename != name and (a.CRC,a.file_size)!=(b.CRC,b.file_size):
                raise ValueError('本編データの検証失敗: '+a.filename)


def apply_cover(db,bid,blob,old_cover,internal,expected):
    image_info(blob)
    if db.cover(bid) != old_cover:
        raise ValueError('本棚の表紙が変更されました')
    # Keep full original CBZ in a temporary directory until both writes succeed.
    # Persist the previous cover and original first image in the book's data folder.
    prefix = 'data/cover-backup-'+uuid4().hex[:12]+'/'
    with tempfile.TemporaryDirectory(prefix='calibre-cover-') as td:
        backups = {}
        if old_cover:
            backups[prefix+'library-cover.jpg'] = BytesIO(old_cover)
        original = Path(td)/'original.cbz'
        modified = Path(td)/'modified.cbz'
        if internal:
            db.copy_format_to(bid,'CBZ',str(original))
            name,page = first_page(original)
            if (name,page) != expected:
                raise ValueError('CBZの先頭画像が変更されました')
            replacement = encode_like(blob,page)
            backups[prefix+'first-page'+Path(name).suffix.lower()] = BytesIO(page)
            backups[prefix+'page-name.txt'] = BytesIO(name.encode('utf-8'))
            rebuild_cbz(original,modified,name,replacement)
        if backups:
            stored = db.add_extra_files(bid,backups,replace=False,auto_rename=False)
            if not all(stored.get(k) for k in backups):
                raise ValueError('元表紙のバックアップに失敗')
        changed = False
        try:
            if internal:
                changed = True
                with modified.open('rb') as stream:
                    if not db.add_format(bid,'CBZ',stream,replace=True,run_hooks=False):
                        raise ValueError('CBZの更新失敗')
            db.set_cover({bid:blob})
        except Exception as exc:
            try:
                if changed:
                    with original.open('rb') as stream:
                        if not db.add_format(bid,'CBZ',stream,replace=True,run_hooks=False):
                            raise ValueError('CBZ復元失敗')
                db.set_cover({bid:old_cover})
            except Exception as rollback:
                # Keep the original archive if rollback itself fails.
                rescue = Path(tempfile.mkdtemp(prefix='calibre-cover-rescue-'))/'original.cbz'
                if changed:
                    shutil.copyfile(original,rescue)
                raise ValueError(f'{exc}; 復元失敗: {rollback}; 元CBZ: {rescue}') from exc
            raise


LOCAL_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.avif', '.bmp', '.tif', '.tiff'}


def read_local_cover(path):
    path = Path(path)
    if path.stat().st_size > LIMIT:
        raise ValueError('画像が大きすぎます')
    blob = path.read_bytes()
    w,h = image_info(blob)
    # AVIF from Amazon may not be supported by Qt's image decoder.
    # Use the actual detected format rather than the filename extension.
    with Image.open(BytesIO(blob)) as src:
        if src.format != 'JPEG' or src.mode != 'RGB' or src.getexif().get(274,1) != 1:
            im = ImageOps.exif_transpose(src).convert('RGBA')
            rgb = Image.new('RGB', im.size, 'white')
            rgb.paste(im, mask=im.getchannel('A'))
            buf = BytesIO()
            rgb.save(buf, 'JPEG', quality=100, subsampling=0)
            blob = buf.getvalue()
            image_info(blob)
    return ('手動指定: '+path.name, str(path), w,h,blob)


def local_assignments(keys, paths):
    """Never shift a later volume into a missing volume's slot."""
    numbers = {bid:index_number(k[3]) if k[2] else None for bid,k in keys.items()}
    counts = Counter(numbers.values())
    by_number = defaultdict(list)
    for path in paths:
        number = volume_number(Path(path).name)
        if number is not None:
            by_number[number].append(path)
    if len({k[2] for k in keys.values()}) != 1 or not next(iter(keys.values()))[2]:
        return {}
    return {bid:by_number[n][0] for bid,n in numbers.items()
            if n is not None and counts[n]==1 and len(by_number[n])==1}


def thumb(blob):
    p=QPixmap()
    if blob and p.loadFromData(blob):
        return p.scaled(QSize(145,200),Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation)
    return p


def dimensions(blob):
    try:
        w,h=image_info(blob)
        return f'{w}×{h}'
    except Exception:
        return 'なし・不明'


def edit_covers(action):
    gui=action.gui
    db,ids=selected(action)
    if not ids:
        return error_dialog(gui,'高画質の表紙を取得','書籍を選択してください。',show=True)
    keys={bid:identity(db,bid) for bid in ids}
    ids=sorted(ids,key=lambda bid:(keys[bid][2] or keys[bid][0],keys[bid][3] or 0,bid))
    busy=False
    class CoverDialog(QDialog):
        def reject(self):
            if not busy:
                super().reject()
        def closeEvent(self,ev):
            if busy:
                ev.ignore()
            else:
                super().closeEvent(ev)
    dlg=CoverDialog(gui)
    dlg.setWindowTitle('高画質の表紙を取得')
    dlg.resize(1120,780)
    layout=QVBoxLayout(dlg)
    layout.addWidget(QLabel('現在の表紙と候補を比較し、必要な巻だけ更新できます。候補は画像の解像度順です。'))
    controls=QHBoxLayout()
    search=QPushButton('全冊を検索')
    manual=QPushButton('画像ファイルから指定')
    folder_button=QPushButton('フォルダから一括指定')
    sequential=QPushButton('ファイル名順で割り当て')
    sequential.setEnabled(False)
    url=QLineEdit()
    url.setPlaceholderText('作品名・検索語 / 単冊ならAmazon商品URL・ISBN・BOOK☆WALKER URL')
    url.setEnabled(len(ids)==1 or len({keys[b][2] for b in ids})==1 and bool(keys[ids[0]][2]))
    controls.addWidget(search)
    controls.addWidget(manual)
    controls.addWidget(folder_button)
    controls.addWidget(url,1)
    amazon=QCheckBox('Amazon.co.jpも検索')
    amazon.setChecked(True)
    controls.addWidget(amazon)
    amazon_button=QPushButton('Amazonだけ検索')
    controls.addWidget(amazon_button)
    layout.addLayout(controls)
    layout.addWidget(sequential, alignment=Qt.AlignmentFlag.AlignLeft)
    scroll=QScrollArea()
    scroll.setWidgetResizable(True)
    panel=QWidget()
    grid=QGridLayout(panel)
    grid.setAlignment(Qt.AlignmentFlag.AlignTop|Qt.AlignmentFlag.AlignLeft)
    scroll.setWidget(panel)
    layout.addWidget(scroll,1)
    status=QLabel()
    status.setWordWrap(True)
    layout.addWidget(status)
    bottom=QHBoxLayout()
    internal=QCheckBox('CBZの先頭画像も差し替える（下の先頭ページを確認）')
    internal.setChecked(False)
    save=QPushButton('チェックした書籍を更新')
    close=QPushButton('閉じる')
    maximize=QPushButton('最大化')
    for widget in (internal,save,maximize,close):
        bottom.addWidget(widget)
    layout.addLayout(bottom)
    rows={}
    old={}
    pages={}
    results={}
    local_items=[]
    identifiers={bid:dict(db.field_for('identifiers',bid) or {}) for bid in ids}
    cancelled=Event()

    def update_state(*args):
        n=sum(1 for bid,(check,combo,_,_) in rows.items() if check.isChecked() and combo.currentData() is not None)
        save.setEnabled(not busy and n>0)
        status.setText(f'{n}/{len(ids)}冊を更新可能')

    def show_candidate(bid):
        check,combo,new,label=rows[bid]
        ix=combo.currentData()
        if ix is None:
            new.clear()
            label.setText('未選択')
        else:
            source,link,w,h,blob=results[bid][ix]
            new.setPixmap(thumb(blob))
            label.setText(f'{source} / {w}×{h}')
            label.setToolTip(link)
            if source.startswith('手動指定:'):
                check.setChecked(True)
        update_state()

    for i,bid in enumerate(ids):
        title,_,series,idx=keys[bid]
        old[bid]=db.cover(bid)
        try:
            path=db.format_abspath(bid,'CBZ')
            pages[bid]=first_page(path) if path else None
        except Exception:
            pages[bid]=None
        card=QWidget()
        col=QVBoxLayout(card)
        heading=QLabel(f'{series} {idx:g}巻' if series and idx is not None else title)
        heading.setWordWrap(True)
        col.addWidget(heading)
        previews=QHBoxLayout()
        for name,blob in [('本棚 '+dimensions(old[bid]),old[bid]),('CBZ先頭',pages[bid][1] if pages[bid] else None)]:
            c=QVBoxLayout()
            c.addWidget(QLabel(name))
            pic=QLabel()
            pic.setFixedSize(145,200)
            pic.setAlignment(Qt.AlignmentFlag.AlignCenter)
            pic.setPixmap(thumb(blob))
            c.addWidget(pic)
            previews.addLayout(c)
        c=QVBoxLayout()
        c.addWidget(QLabel('新しい表紙'))
        new=QLabel()
        new.setFixedSize(145,200)
        new.setAlignment(Qt.AlignmentFlag.AlignCenter)
        c.addWidget(new)
        previews.addLayout(c)
        col.addLayout(previews)
        combo=QComboBox()
        combo.addItem('候補なし',None)
        label=QLabel()
        label.setWordWrap(True)
        check=QCheckBox('更新する')
        check.setChecked(False)
        col.addWidget(combo)
        col.addWidget(label)
        col.addWidget(check)
        rows[bid]=(check,combo,new,label)
        combo.currentIndexChanged.connect(lambda _,bid=bid:show_candidate(bid))
        check.toggled.connect(update_state)
        grid.addWidget(card,i//2,i%2)

    def set_results(bid,found,errors,local_index=None,folder_mode=False):
        results[bid]=found
        check,combo,new,label=rows[bid]
        combo.blockSignals(True)
        combo.clear()
        combo.addItem('更新しない',None)
        for i,(source,link,w,h,blob) in enumerate(found):
            combo.addItem(f'{source}: {w}×{h}',i)
        preferred=next((i for i,item in enumerate(found) if not item[0].startswith('Amazon')),None)
        if folder_mode:
            preferred=local_index
            combo.setCurrentIndex(preferred+1 if preferred is not None else 0)
        else:
            combo.setCurrentIndex(preferred+1 if preferred is not None else (1 if found else 0))
        combo.blockSignals(False)
        better=False
        if preferred is not None:
            item=found[preferred]
            try:
                ow,oh=image_info(old[bid])
            except Exception:
                ow=oh=0
            better=item[0].startswith('手動指定') or item[2]*item[3]>ow*oh
        check.setChecked(better and (not url.text().strip() or found[preferred][0].startswith('手動指定')) if preferred is not None else False)
        show_candidate(bid)
        if not found:
            label.setText('候補なし: '+' / '.join(errors) if errors else '一致する表紙なし')
            label.setToolTip(label.text())
        elif errors:
            label.setToolTip(label.toolTip()+'\n'+'\n'.join(errors))
        if folder_mode and preferred is None:
            label.setText('巻数の一致なし・重複・別シリーズ。画像を選択してください。')
            check.setChecked(False)

    progress=None
    def finished(found):
        nonlocal busy,progress
        busy=False
        if progress:
            progress.blockSignals(True)
            progress.hide()
            progress.deleteLater()
            progress=None
        if not cancelled.is_set():
            for bid,items,errors in found:
                set_results(bid,items,errors)
        search.setEnabled(True)
        amazon_button.setEnabled(True)
        url.setEnabled(len(ids)==1 or len({keys[b][2] for b in ids})==1 and bool(keys[ids[0]][2]))
        amazon.setEnabled(True)
        manual.setEnabled(True)
        folder_button.setEnabled(True)
        sequential.setEnabled(bool(local_items) and len(local_items)==len(ids) and len({keys[b][2] for b in ids})==1 and bool(keys[ids[0]][2]))
        close.setEnabled(True)
        update_state()

    dispatch=Dispatcher(finished,parent=dlg)
    def advance(n,label):
        if progress is not None:
            progress.setLabelText(label)
            progress.setValue(n)
    update=Dispatcher(advance,parent=dlg)

    def run_search(amazon_only=False):
        nonlocal busy,progress
        if busy:
            return
        explicit=url.text().strip() if url.isEnabled() else ''
        try:
            mode,_,_=parse_search(explicit)
            if len(ids)!=1 and mode in ('amazon','bookwalker'):
                raise ValueError('商品URL・ISBNは単冊選択時のみ指定できます')
            if amazon_only and mode=='bookwalker':
                raise ValueError('Amazon検索には作品名またはAmazonのURLを指定してください')
        except ValueError as exc:
            return error_dialog(dlg,'検索条件',str(exc),show=True)
        busy=True
        cancelled.clear()
        use_amazon=amazon.isChecked() or amazon_only or mode=='amazon'
        search.setEnabled(False)
        amazon_button.setEnabled(False)
        url.setEnabled(False)
        amazon.setEnabled(False)
        manual.setEnabled(False)
        folder_button.setEnabled(False)
        sequential.setEnabled(False)
        local_items.clear()
        close.setEnabled(False)
        save.setEnabled(False)
        progress=QProgressDialog('表紙を検索中…','キャンセル',0,len(ids),dlg)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(0)
        progress.canceled.connect(cancelled.set)
        progress.show()
        class CancelClient(Client):
            def get(self,url,limit=4_000_000):
                if cancelled.is_set():
                    raise ValueError('キャンセル')
                return super().get(url,limit)
        def worker():
            found=[]
            try:
                client=CancelClient()
                cache={}
                for n,bid in enumerate(ids):
                    if cancelled.is_set():
                        break
                    update(n,keys[bid][0])
                    try:
                        items,errors=candidates(client,keys[bid],cache,cancelled,explicit,identifiers[bid] if use_amazon else None,amazon_only)
                    except Exception as exc:
                        items,errors=[],[str(exc)]
                    found.append((bid,items,errors))
            finally:
                dispatch(found)
        Thread(target=worker,daemon=True,name='high-quality-covers').start()

    def assign_folder(sequential_mode=False):
        if not local_items:
            return
        paths=[item[1] for item in local_items]
        if sequential_mode:
            if len(paths)!=len(ids) or len({keys[b][2] for b in ids})!=1 or not keys[ids[0]][2]:
                return error_dialog(dlg,'順番で割り当て','同じシリーズで画像数と冊数が一致する場合のみ利用できます。',show=True)
            if not question_dialog(dlg,'順番で割り当て','選択した本のシリーズ番号順と画像のファイル名順を対応させます。巻数の一致は確認しません。よろしいですか？'):
                return
            mapping=dict(zip(ids,paths))
        elif len(ids)==len(paths)==1:
            mapping={ids[0]:paths[0]}
        else:
            mapping=local_assignments(keys,paths)
        positions={path:i for i,path in enumerate(paths)}
        for bid in ids:
            set_results(bid,local_items,[],local_index=positions.get(mapping.get(bid)),folder_mode=True)
        update_state()

    def load_folder():
        if busy:
            return
        folder=QFileDialog.getExistingDirectory(dlg,'表紙画像が入ったフォルダを指定')
        if not folder:
            return
        try:
            paths=sorted((p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() in LOCAL_EXTENSIONS),key=natural_key)
        except OSError as exc:
            return error_dialog(dlg,'フォルダから一括指定',str(exc),show=True)
        if not paths:
            return error_dialog(dlg,'フォルダから一括指定','対応する画像ファイルがありません。',show=True)
        loaded,errors=[],[]
        for path in paths:
            try:
                loaded.append(read_local_cover(path))
            except Exception as exc:
                errors.append(f'{path.name}: {exc}')
        if not loaded:
            return error_dialog(dlg,'フォルダから一括指定','読み込める画像がありません。',det_msg='\n'.join(errors),show=True)
        local_items[:]=loaded
        sequential.setEnabled(len(loaded)==len(ids) and len({keys[b][2] for b in ids})==1 and bool(keys[ids[0]][2]) and not errors)
        assign_folder()
        if errors:
            info_dialog(dlg,'一括指定',f'{len(loaded)}枚を読み込みました。{len(errors)}枚は読み込めませんでした。',det_msg='\n'.join(errors),show=True)

    def local():
        if busy:
            return
        if len(ids)!=1:
            return load_folder()
        path,_=QFileDialog.getOpenFileName(dlg,'表紙画像を指定','','画像 (*.jpg *.jpeg *.png *.webp *.avif *.bmp *.tif *.tiff)')
        if path:
            try:
                item=read_local_cover(path)
                local_items.clear()
                sequential.setEnabled(False)
                set_results(ids[0],[item],[])
            except Exception as exc:
                error_dialog(dlg,'表紙を指定',str(exc),show=True)

    def write():
        nonlocal busy
        if busy:
            return
        chosen=[(bid,results[bid][combo.currentData()]) for bid,(check,combo,_,_) in rows.items()
                if check.isChecked() and combo.currentData() is not None]
        paths=[item[1] for _,item in chosen if item[0].startswith('手動指定:')]
        if len(paths)!=len(set(paths)):
            return error_dialog(dlg,'表紙を更新','同じ画像が複数冊に指定されています。割り当てを確認してください。',show=True)
        targets=[(bid,item[4]) for bid,item in chosen]
        if not targets:
            return
        use_internal=internal.isChecked()
        if use_internal and any(not pages[bid] for bid,_ in targets):
            return error_dialog(dlg,'CBZ表紙','先頭ページを確認できない書籍が含まれています。チェックを外すか本棚のみ更新してください。',show=True)
        msg=f'{len(targets)}冊の本棚の表紙を更新します。'
        if use_internal:
            msg+='\nCBZの先頭画像も置換します。本編は変更しません。先頭ページが表紙であることを確認してください。'
        if not question_dialog(dlg,'表紙を更新',msg):
            return
        busy=True
        p=QProgressDialog('保存中…','キャンセル',0,len(targets),dlg)
        p.setWindowModality(Qt.WindowModality.WindowModal)
        p.setAutoClose(False)
        p.setAutoReset(False)
        p.setMinimumDuration(0)
        done,errors=[],[]
        try:
            for n,(bid,blob) in enumerate(targets):
                if p.wasCanceled():
                    break
                p.setLabelText(keys[bid][0])
                try:
                    if gui.current_db.new_api is not db or identity(db,bid)!=keys[bid]:
                        raise ValueError('書籍またはライブラリが変更されました')
                    apply_cover(db,bid,blob,old[bid],use_internal,pages[bid])
                    done.append(bid)
                except Exception as exc:
                    errors.append(f'{keys[bid][0]} ({keys[bid][3]}): {exc}')
                p.setValue(n+1)
        finally:
            p.blockSignals(True)
            p.hide()
            p.deleteLater()
            busy=False
        if done:
            gui.library_view.model().refresh_ids(done)
            refresh_shelf(gui)
        info_dialog(dlg,'表紙更新結果',f'{len(done)}/{len(targets)}冊を更新しました。',det_msg='\n'.join(errors),show=True)
        dlg.accept()

    def toggle():
        if dlg.isMaximized():
            dlg.showNormal()
        else:
            dlg.showMaximized()
        maximize.setText('元に戻す' if dlg.isMaximized() else '最大化')
    search.clicked.connect(lambda:run_search(False))
    amazon_button.clicked.connect(lambda:run_search(True))
    url.returnPressed.connect(lambda:run_search(False))
    manual.clicked.connect(local)
    folder_button.clicked.connect(load_folder)
    sequential.clicked.connect(lambda:assign_folder(True))
    save.clicked.connect(write)
    close.clicked.connect(dlg.reject)
    maximize.clicked.connect(toggle)
    update_state()
    # Let users choose the search keyword/source before starting network work.
    dlg.exec()
