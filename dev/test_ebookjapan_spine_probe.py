"""Offline regression tests for ebookjapan_spine_probe.py."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

MODULE = Path(__file__).with_name('ebookjapan_spine_probe.py')
spec = importlib.util.spec_from_file_location('spine_probe', MODULE)
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


def product(title='焔の眼', author='押切蓮介', vol=1, code='A000071611',
            image='FBS37760.jpg?1778552746000', title_id='12345'):
    return {'publicationCd': code, 'name': f'{title} {vol}巻', 'author': author,
            'title': {'titleId': title_id}, 'goods': {'imageFileName': image},
            'trialGoods': {'imageFileName': 'sample.jpg'}}


class FakeClient:
    def __init__(self, root, links=None):
        self.root = root
        self.page_links = links or []

    def product(self, code):
        return {'publication': self.root} if code == self.root['publicationCd'] else {'publication': None}

    def links(self, url):
        return self.page_links


class ProbeTests(unittest.TestCase):
    def test_volume_and_unicode(self):
        self.assertEqual(p.split_volume('ＢＬＡＭＥ！　10巻'), ('BLAME!', 10))
        self.assertEqual(p.normalize('弐瓶 勉'), p.normalize('弐瓶勉'))
        self.assertEqual(p.split_volume('人形の国（９）'), ('人形の国', 9))

    def test_only_real_goods(self):
        a = product()
        data = {'publication': a, 'foo': [
            {'publicationCd': 'A000071612', 'name': '焔の眼 2巻',
             'author': '押切蓮介', 'titleId': '12345',
             'goods': {'imageFileName': 'FBS59960.jpg'}}]}
        result = p.records_from_json(data)
        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['imageFileName'], 'FBS37760.jpg?1778552746000')
        self.assertFalse(any(x['imageFileName'] == 'sample.jpg' for x in result))

    def test_wrong_editions_and_duplicate_volume_skipped(self):
        root = product()
        data = {'publication': root, 'items': [
            product(vol=2, code='A000071612', image='FBS59960.jpg'),
            product(title='新装版 焔の眼', vol=3, code='A000071613', image='FBS70260.jpg'),
            product(vol=2, code='A000071614', image='FBS93560.jpg')]}
        result = p.collect(FakeClient(root), '焔の眼', '押切蓮介',
                           'A000071611', data)
        self.assertEqual(list(result), [1])
        with self.assertRaisesRegex(ValueError, 'does not exactly match'):
            p.collect(FakeClient(root), '新装版 焔の眼', '押切蓮介',
                      'A000071611', data)

    def test_store_parser(self):
        x = p.BookLinks()
        x.feed('<a href="/books/107436/A000014804/">BLAME! 1巻</a>'
               '<a href="/books/308098/">新装版 BLAME!</a>')
        self.assertEqual(x.links[0][:2], ('107436', 'A000014804'))
        self.assertEqual(x.links[1][:2], ('308098', None))

    def test_unknown_or_invalid_spine_skipped(self):
        self.assertIsNone(p.jpeg_size(b'not-jpg'))
        self.assertIsNone(p.image_name('../../bad.jpg'))
        self.assertIsNone(p.image_name('http://bad.com/a.jpg'))

    def test_existing_file_is_never_changed(self):
        root = product()
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / p.clean_name('焔の眼 - 押切蓮介')
            folder.mkdir()
            (folder / '001.jpg').write_bytes(b'keep')
            result = p.probe(FakeClient(root), '焔の眼', '押切蓮介',
                             Path(temp), 'A000071611')
            self.assertEqual(result, 1)
            self.assertEqual((folder / '001.jpg').read_bytes(), b'keep')
            self.assertTrue((folder / 'report.json').is_file())


if __name__ == '__main__':
    unittest.main()
