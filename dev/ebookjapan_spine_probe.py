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
    for code in codes[:25]:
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
        raw_vol = row.get('volumeName')
        if raw_vol is None:
            raw_vol = split_volume(row.get('name'))[1]
        if not re.fullmatch(r'[0-9]{1,3}', str(raw_vol)):
            continue
        vol = int(raw_vol)
        pc = row.get('publicationCd', '')
        img = image_name((row.get('goods') or {}).get('imageFileName'))
        if vol < 1 or not CODES.fullmatch(pc) or not img:
            continue
        item = {'publicationCd': pc, 'imageFileName': img}
        if vol not in selected:
            selected[vol] = item
        elif selected[vol] != item:
            selected[vol] = None
    return {v: row for v, row in selected.items() if row is not None}


def collect_complete(client, title, author, code, data):
    matched = collect(client, title, author, code, data)
    if not matched:
        return matched
    root = data.get('response', data)['publication']
    sid = str(root['title']['titleId'])
    # The sync endpoint can return a window of volumes around its seed.
    # Follow explicitly advertised volume codes from the same series page.
    codes = list(data.get('_series_codes', []))
    if not codes and min(matched) > 1:
        codes = [c for series_id, c, _ in client.links(STORE + '/books/' + sid + '/')
                 if c and series_id in ('', sid)]
    checked = {code, *(row['publicationCd'] for row in matched.values())}
    conflicts = set()
    def gaps():
        return set(range(1, max(matched, default=0) + 1)) - set(matched)
    # Only request more metadata when the existing numbered range has gaps.
    # Always validate the seed series before merging; unrelated Nuxt codes are ignored.
    for extra in dict.fromkeys(codes):
        if not gaps() or extra in checked:
            continue
        checked.add(extra)
        try:
            response = client.product(extra)
            p = response.get('publication') or {}
            if str((p.get('title') or {}).get('titleId', '')) != sid:
                continue
            more = collect(client, title, author, extra, response)
        except (HTTPError, URLError, ValueError) as exc:
            print(f'  Additional product {extra}: {exc}', flush=True)
            continue
        for vol, item in more.items():
            if vol in conflicts:
                continue
            if vol in matched and matched[vol]['publicationCd'] != item['publicationCd']:
                matched.pop(vol)
                conflicts.add(vol)
            else:
                matched.setdefault(vol, item)
        print(f'  Additional series metadata: {len(matched)} volumes', flush=True)
    missing = sorted(gaps())
    if missing:
        print(f'  WARNING: missing or ambiguous volumes: {missing}', flush=True)
    return matched


def probe(client, title, author, out_dir, publication_code=None):
    print(f'\n=== {title} / {author} ===', flush=True)
    if publication_code:
        data = client.product(publication_code)
        seed = publication_code
    else:
        seed, data = find_seed(client, title, author)
    matched = collect_complete(client, title, author, seed, data)
    if not matched:
        raise ValueError('no unambiguous, numbered volumes; skipped')
    folder = out_dir / clean_name(title + ' - ' + author)
    folder.mkdir(parents=True, exist_ok=True)
    hashes = {}
    report = {'title': title, 'author': author, 'seed': seed, 'volumes': []}
    for vol, item in sorted(matched.items()):
        file = folder / f'{vol:03d}.jpg'
        url = SPINES + item['imageFileName']
        row = {'volume': vol, 'publicationCd': item['publicationCd'], 'url': url}
        if file.exists():
            row['status'] = 'existing'
        else:
            try:
                blob = client.get(url, limit=2_000_000)
                dimensions = jpeg_size(blob)
                if not dimensions or dimensions[0] == 0 or dimensions[1] < dimensions[0] * 3:
                    row['status'] = 'not a tall JPEG spine'
                else:
                    digest = hashlib.sha256(blob).hexdigest()
                    if digest in hashes:
                        row['status'] = f'duplicate image of volume {hashes[digest]}'
                    else:
                        tmp = file.with_suffix('.jpg.tmp')
                        tmp.write_bytes(blob)
                        tmp.replace(file)
                        hashes[digest] = vol
                        row.update(status='saved', width=dimensions[0], height=dimensions[1])
            except (HTTPError, URLError, ValueError) as exc:
                row['status'] = f'failed: {exc}'
        report['volumes'].append(row)
        print(f'  {vol:03d}: {row["status"]}', flush=True)
    (folder / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    thumbs = []
    for row in report['volumes']:
        if row['status'] in ('saved', 'existing'):
            n = row['volume']
            thumbs.append(f'<figure><img src="{n:03d}.jpg" alt="{n}巻"><figcaption>{n}巻</figcaption></figure>')
    page = f'<!doctype html><meta charset="utf-8"><title>{html.escape(title)}</title>'
    page += '<style>body{font-family:sans-serif;background:#eee}main{display:flex;align-items:start;gap:5px;flex-wrap:wrap}figure{margin:0;text-align:center}img{height:304px;width:auto}</style>'
    page += f'<h1>{html.escape(title)} / {html.escape(author)}</h1><main>' + ''.join(thumbs) + '</main>'
    (folder / 'preview.html').write_text(page, encoding='utf-8')
    return len(thumbs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--title', help='exact title, including 新装版 if applicable')
    parser.add_argument('--author', help='author name')
    parser.add_argument('--publication', help='known ebookjapan A... code (avoids search)')
    parser.add_argument('--demo', action='store_true', help='probe four sample manga')
    parser.add_argument('--output', type=Path, default=Path.home() / 'ebookjapan-spine-test')
    parser.add_argument('--interval', type=float, default=1.5, help='minimum seconds between HTTP requests')
    args = parser.parse_args(argv)
    if args.interval < 1:
        parser.error('--interval must be at least 1 second')
    if args.demo == bool(args.title or args.author):
        parser.error('choose --demo OR both --title and --author')
    if not args.demo and not (args.title and args.author):
        parser.error('--title and --author must be provided together')
    if args.publication and (args.demo or not CODES.fullmatch(args.publication)):
        parser.error('--publication requires one title/author and A + nine digits')
    client = Client(args.interval)
    tasks = DEMO if args.demo else [(args.title, args.author)]
    failed = 0
    for title, author in tasks:
        try:
            count = probe(client, title, author, args.output, args.publication)
            if not count:
                failed += 1
        except (HTTPError, URLError, ValueError, json.JSONDecodeError, OSError) as exc:
            failed += 1
            print(f'  SKIPPED: {exc}', file=sys.stderr, flush=True)
    print(f'\nOutput: {args.output}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
