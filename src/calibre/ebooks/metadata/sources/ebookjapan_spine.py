#!/usr/bin/env python3
"""Independent ebookjapan spine-image probe. Never accesses a calibre library.

Requires Python 3.9+; standard library only. This is a diagnostic prototype,
not a supported ebookjapan API client. It skips uncertain matches by design.
"""
import argparse
import hashlib
import html
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

STORE = 'https://ebookjapan.yahoo.co.jp'
SPINES = 'https://cache2-ebookjapan.akamaized.net/contents/images-b/'
DEMO = [('焔の眼', '押切蓮介'), ('BLAME!', '弐瓶勉'),
        ('シドニアの騎士', '弐瓶勉'), ('人形の国', '弐瓶勉')]
CODES = re.compile(r'^A\d{9}$')
BOOK_LINK = re.compile(r'^/books/(\d{3,9})(?:/(A\d{9}))?/?$')
VOL = re.compile(r'(?:[\(（]\s*(\d{1,3})\s*[\)）]|(?:第\s*)?(\d{1,3})\s*(?:巻|冊)|\s(\d{1,3})$)')


def normalize(s):
    return re.sub(r'[\s\u3000・･!！:：\-‐－_]+', '', unicodedata.normalize('NFKC', str(s or ''))).casefold()


def split_volume(s):
    s = unicodedata.normalize('NFKC', str(s or '')).strip()
    m = VOL.search(s)
    if not m or m.end() != len(s):
        return s.strip(), None
    return s[:m.start()].strip(), int(next(x for x in m.groups() if x is not None))


def clean_name(s):
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', s).strip(' .')[:65] or 'untitled'


class BookLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.href = None
        self.buf = []

    def handle_starttag(self, tag, attrs):
        if tag != 'a':
            return
        a = dict(attrs)
        href = html.unescape(a.get('href', '')).split('?')[0].split('#')[0]
        if href.startswith(STORE):
            href = href[len(STORE):]
        m = BOOK_LINK.fullmatch(href)
        self.href = (m.group(1), m.group(2)) if m else None
        self.buf = []
        if self.href:
            self.buf.append(a.get('title', '') or a.get('aria-label', ''))

    def handle_data(self, data):
        if self.href:
            self.buf.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self.href:
            self.links.append((*self.href, ' '.join(self.buf).strip()))
            self.href = None
            self.buf = []


def jpeg_size(blob):
    if not blob.startswith(b'\xff\xd8'):
        return None
    i = 2
    while i + 4 <= len(blob):
        if blob[i] != 0xff:
            return None
        while i < len(blob) and blob[i] == 0xff:
            i += 1
        if i >= len(blob):
            break
        marker = blob[i]
        i += 1
        if marker in (0xd8, 0xd9, 0x01) or 0xd0 <= marker <= 0xd7:
            continue
        if marker == 0xda:
            break
        if i + 2 > len(blob):
            break
        n = int.from_bytes(blob[i:i + 2], 'big')
        if n < 2 or i + n > len(blob):
            return None
        if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf) and n >= 7:
            return (int.from_bytes(blob[i + 5:i + 7], 'big'),
                    int.from_bytes(blob[i + 3:i + 5], 'big'))
        i += n
    return None


def image_name(value):
    if not isinstance(value, str):
        return None
    name = value.split('?', 1)[0]
    if not re.fullmatch(r'[A-Za-z0-9_-]+\.(?:jpe?g)', name, re.I):
        return None
    # Keep the cache-busting query if present, but never accept arbitrary URL/path.
    suffix = value[len(name):]
    if suffix and not re.fullmatch(r'\?\d{1,20}', suffix):
        return None
    return value


def records_from_json(data):
    """Extract actual goods, never trialGoods, onSaleGoods or rentalGoods."""
    found = {}

    def walk(obj, inherited=None):
        if isinstance(obj, list):
            for elem in obj:
                walk(elem, inherited)
            return
        if not isinstance(obj, dict):
            return
        code = obj.get('publicationCd')
        context = dict(inherited or {})
        for key in ('author', 'name', 'titleId'):
            if isinstance(obj.get(key), (str, int)):
                context[key] = obj[key]
        if isinstance(obj.get('title'), dict) and obj['title'].get('titleId'):
            context['titleId'] = obj['title']['titleId']
        if isinstance(code, str) and CODES.fullmatch(code):
            if context.get('publicationCd') not in (None, code):
                context.pop('name', None)  # Never inherit a sibling's volume name.
            context['publicationCd'] = code
        goods = obj.get('goods')
        if isinstance(goods, dict) and image_name(goods.get('imageFileName')) and CODES.fullmatch(str(context.get('publicationCd', ''))):
            # Record only the directly attached product, not a preview or sale variant.
            item = {'publicationCd': context['publicationCd'],
                    'name': str(context.get('name', '')),
                    'author': str(context.get('author', '')),
                    'titleId': str(context.get('titleId', '')),
                    'imageFileName': image_name(goods['imageFileName'])}
            found.setdefault(item['publicationCd'], item)
        for key, val in obj.items():
            if key in ('goods', 'onSaleGoods', 'trialGoods', 'rentalGoods'):
                continue
            if isinstance(val, (list, dict)):
                # Avoid passing a specific volume's name to sibling volumes.
                walk(val, context if key not in ('relatedPublications', 'publications', 'volumes', 'items') else
                     {k: v for k, v in context.items() if k in ('author', 'titleId')})

    walk(data)
    return list(found.values())


class Client:
    def __init__(self, interval=1.5):
        self.interval = interval
        self.last_request = 0.0

    def get(self, url, limit=4_000_000):
        pause = self.interval - (time.monotonic() - self.last_request)
        if pause > 0:
            time.sleep(pause)
        req = Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (compatible; CalibreSpineProbe/0.1)',
            'Accept': 'application/json,text/html,image/jpeg,*/*;q=0.5',
            'Accept-Language': 'ja-JP,ja;q=0.9'})
        try:
            with urlopen(req, timeout=20) as response:
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise ValueError('response exceeds size limit')
                return body
        finally:
            self.last_request = time.monotonic()

    def product(self, code):
        if not CODES.fullmatch(code):
            raise ValueError('invalid publicationCd')
        url = STORE + '/proxy/apis/books/book/sync?publicationCd=' + code
        data = json.loads(self.get(url).decode('utf-8-sig'))
        return data.get('response', data)

    def page(self, url):
        return self.get(url, limit=12_000_000).decode('utf-8', 'replace')

    def links(self, url):
        return extract_links(self.page(url))


def nuxt_data(page):
    m = re.search(r'<script\b[^>]*\bid=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>', page, re.S | re.I)
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def exact_search_series(page, title, author):
    data = nuxt_data(page)

    def deref(i):
        return data[i] if type(i) is int and 0 <= i < len(data) else None

    matches = set()
    for row in data:
        if not isinstance(row, dict) or 'unificationTitleName' not in row:
            continue
        name = deref(row.get('unificationTitleName'))
        person = deref(row.get('unificationTitleAuthor'))
        sid = deref(row.get('unificationTitleId'))
        pub = deref(row.get('publicationTitle'))
        if not isinstance(person, dict) or not isinstance(pub, dict):
            continue
        if (normalize(name) == normalize(title) and
                normalize(deref(person.get('authorName'))) == normalize(author)):
            actual = deref(pub.get('titleId')) or sid
            if re.fullmatch(r'\d{3,9}', str(actual)):
                matches.add(str(actual))
    return sorted(matches)


def extract_links(page):
    parser = BookLinks()
    parser.feed(page)
    links = list(parser.links)
    raw = html.unescape(page).replace(r'\/', '/').replace(r'\u002F', '/').replace(r'\u002f', '/').replace(r'\"', '"')
    for m in re.finditer(r'/books/(\d{3,9})(?:/(A\d{9}))?(?=[/?#"\s<]|$)', raw):
        links.append((m.group(1), m.group(2), ''))
    # Nuxt serializes object values as indexes into a shared array, not as
    # ordinary JSON key/value pairs. Publication codes are standalone strings.
    for value in nuxt_data(page):
        if isinstance(value, str) and CODES.fullmatch(value):
            links.append(('', value, ''))
    for m in re.finditer(r'"publicationCd"\s*:\s*"(A\d{9})"', raw):
        links.append(('', m.group(1), ''))
    return list(dict.fromkeys((sid, code, '') for sid, code, _ in links))


def find_seed(client, title, author):
    series_ids = set()
    for keyword in dict.fromkeys((title + ' ' + author, title)):
        page = client.page(STORE + '/search/?keyword=' + quote(keyword))
        series_ids.update(exact_search_series(page, title, author))
        print(f'  Search: {keyword} ({len(series_ids)} exact series matches)', flush=True)
    if len(series_ids) != 1:
        diagnostic = Path.home() / (clean_name(title) + '-ebookjapan-search-debug.html')
        diagnostic.write_text(page, encoding='utf-8')
        raise ValueError(f'{len(series_ids)} exact series matches; search HTML: {diagnostic}')
    sid = next(iter(series_ids))
    page = client.page(STORE + '/books/' + sid + '/')
    links = extract_links(page)
    codes = list(dict.fromkeys(code for series_id, code, _ in links
                              if code and series_id == sid))
    codes.extend(c for series_id, c, _ in links if c and not series_id and c not in codes)
    print(f'  Series {sid}: {len(codes)} product codes', flush=True)
    for index, code in enumerate(codes[:10], 1):
        print(f'  Checking product {index}/10: {code}', flush=True)
        try:
            data = client.product(code)
        except (HTTPError, URLError, ValueError) as exc:
            print(f'  Product {code}: {exc}', flush=True)
            continue
        p = data.get('publication')
        if not isinstance(p, dict):
            continue
        series = p.get('title') or {}
        if (str(series.get('titleId', '')) == sid and
                normalize(series.get('name')) == normalize(title) and
                normalize(p.get('author')) == normalize(author)):
            data['_series_codes'] = codes
            return code, data
    diagnostic = Path.home() / (clean_name(title) + '-ebookjapan-series-debug.html')
    diagnostic.write_text(page, encoding='utf-8')
    raise ValueError(f'no validated product in series {sid}; series HTML: {diagnostic}')


def collect(client, title, author, code, data):
    data = data.get('response', data)
    root = data.get('publication')
    if not isinstance(root, dict):
        raise ValueError('publication missing from API response')
    series = root.get('title') or {}
    title_id = str(series.get('titleId', ''))
    base = series.get('name') or split_volume(root.get('name'))[0]
    if (normalize(base) != normalize(title) or
            normalize(author) != normalize(root.get('author', '')) or not title_id):
        raise ValueError('seed metadata does not exactly match requested work/edition/author')
    candidates = [root]
    for key in ('sameTitlePublications', 'purchasablePublications'):
        rows = (data.get(key) or {}).get('data')
        if isinstance(rows, list):
            candidates.extend(rows)
    # Compatibility with older synthetic tests and previously supported layouts.
    if isinstance(data.get('items'), list):
        candidates.extend(data['items'])
    selected = {}
    for row in candidates:
        if not isinstance(row, dict):
            continue
        series = row.get('title') or {}
        if str(series.get('titleId', '')) != title_id:
            continue
        row_title = series.get('name') or split_volume(row.get('name'))[0]
        if normalize(row_title) != normalize(title):
            continue
        if row.get('author') and normalize(row['author']) != normalize(author):
            continue
        if row.get('volumeBranchNo', 0) != 0:
            continue
        raw_vol = unicodedata.normalize('NFKC', str(row.get('volumeName') or '')).strip()
        match = re.fullmatch(r'(?:第\s*)?([0-9]{1,3})\s*(?:巻|冊)?', raw_vol)
        if match:
            vol = int(match.group(1))
        elif not raw_vol:
            _, vol = split_volume(row.get('name'))
            # The first volume sometimes has neither a volume label nor a
            # numbered product title. Require an exact title and sort number 1.
            if vol is None and str(row.get('volumeSortNo')) == '1' and normalize(row.get('name')) == normalize(title):
                vol = 1
            if vol is None:
                continue
        else:
            continue
        pc = row.get('publicationCd', '')
        img = image_name((row.get('goods') or {}).get('imageFileName'))
        if vol < 1 or not CODES.fullmatch(pc) or not img:
            continue
        item = {'publicationCd': pc, 'imageFileName': img}
        if vol not in selected:
            selected[vol] = item
        elif selected[vol] is not None:
            prev = selected[vol]
            if (prev['publicationCd'] == pc and
                    prev['imageFileName'].split('?', 1)[0] == img.split('?', 1)[0]):
                # Sale/free variants share the actual image but may differ in
                # cache timestamps. Prefer the latest advertised URL.
                def stamp(value):
                    return int(value.partition('?')[2] or '0')
                if stamp(img) > stamp(prev['imageFileName']):
                    selected[vol] = item
            else:
                selected[vol] = None
    return {v: row for v, row in selected.items() if row is not None}


def collect_complete(client, title, author, code, data):
    matched = collect(client, title, author, code, data)
    missing = sorted(set(range(1, max(matched, default=0) + 1)) - set(matched))
    if missing:
        print(f'  WARNING: missing or ambiguous volumes: {missing}', flush=True)
    return matched



def search_candidates(client, keyword):
    """Return display metadata and explicit series IDs; never auto-select."""
    data = nuxt_data(client.page(STORE + '/search/?keyword=' + quote(keyword)))
    def deref(i):
        return data[i] if type(i) is int and 0 <= i < len(data) else None
    found = {}
    for row in data:
        if not isinstance(row, dict) or 'unificationTitleName' not in row:
            continue
        name = deref(row.get('unificationTitleName'))
        person = deref(row.get('unificationTitleAuthor'))
        pub = deref(row.get('publicationTitle'))
        sid = deref(pub.get('titleId')) if isinstance(pub, dict) else None
        sid = sid or deref(row.get('unificationTitleId'))
        author = deref(person.get('authorName')) if isinstance(person, dict) else ''
        if name and re.fullmatch(r'\d{3,9}', str(sid)):
            found[str(sid)] = (str(name), str(author or ''), str(sid))
    return list(found.values())


def parse_source(value):
    from urllib.parse import urlsplit
    value = value.strip()
    if CODES.fullmatch(value):
        return '', value
    if re.fullmatch(r'\d{3,9}', value):
        return value, ''
    url = urlsplit(value)
    if url.scheme != 'https' or url.netloc != 'ebookjapan.yahoo.co.jp':
        raise ValueError('ebookjapanの作品ページURLを指定してください')
    match = BOOK_LINK.fullmatch(url.path)
    if not match:
        raise ValueError('作品または巻のページURLを指定してください')
    return match.group(1), match.group(2) or ''


def explicit_seed(client, source):
    sid, code = parse_source(source)
    if code:
        codes = [code]
    else:
        links = client.links(STORE + '/books/' + sid + '/')
        codes = list(dict.fromkeys(c for i, c, _ in links if c and i == sid))
        codes += list(dict.fromkeys(c for i, c, _ in links if c and not i and c not in codes))
    for code in codes[:10]:
        try:
            data = client.product(code)
        except (HTTPError, URLError, ValueError):
            continue
        p = data.get('publication') or {}
        title = p.get('title') or {}
        actual = str(title.get('titleId', ''))
        if actual and (not sid or actual == sid) and title.get('name'):
            return code, data, actual, title['name'], p.get('author') or ''
    raise ValueError('指定作品の商品情報を確認できませんでした')
