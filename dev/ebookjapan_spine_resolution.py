"""Compare public spine CDN image size variants without modifying calibre."""
from urllib.request import Request, urlopen
from pathlib import Path
from hashlib import sha256
from time import sleep
from ebookjapan_spine_probe import jpeg_size

out = Path(r'D:\calibre-spine-resolution-test')
out.mkdir(parents=True, exist_ok=True)
base = 'https://cache2-ebookjapan.akamaized.net/contents/images-b/FBS37760.jpg'
q = '1778552746000'
variants = {
    '01-original-request': '?' + q,
    '02-no-query': '',
    '03-width64': '?imwidth=64',
    '04-width128': '?imwidth=128',
    '05-width256': '?imwidth=256',
    '06-width1024': '?imwidth=1024',
    '07-timestamp-width128': '?' + q + '&imwidth=128',
    '08-resize': '?im=Resize,width=128,height=1216',
    '09-format': '?imformat=generic',
}
lines = []
for name, suffix in variants.items():
    try:
        req = Request(base + suffix, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'image/jpeg'})
        with urlopen(req, timeout=10) as r:
            blob = r.read(4_000_001)
        size = jpeg_size(blob)
        if size and len(blob) <= 4_000_000:
            (out / (name + '.jpg')).write_bytes(blob)
        line = f'{name}: {size}, {len(blob)} bytes, SHA256={sha256(blob).hexdigest()[:16]}'
    except Exception as e:
        line = f'{name}: {e}'
    print(line, flush=True)
    lines.append(line)
    sleep(1.5)
(out / 'report.txt').write_text('\n'.join(lines), encoding='utf-8')
print(out)
