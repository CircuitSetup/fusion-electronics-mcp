import hashlib
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from fusion_mcp import datasheets as DS
from isolated_profile import isolated_profile


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.enterContext(isolated_profile(self.tmp.name))
        import pymupdf
        doc = pymupdf.open()
        page = doc.new_page()
        page.insert_text((72, 72), 'Synthetic regulator. Keep CIN near VIN. Revision A.')
        self.pdf = doc.tobytes()
        doc.close()

    def acquire(self, raw=None):
        with patch.object(DS, '_download', return_value=(raw or self.pdf, 'https://vendor.example/ic.pdf')):
            return DS.acquire('https://vendor.example/ic.pdf', ['vendor.example'],
                              'TEST-IC', 'QFN', 'A', 'datasheet', self.tmp.name)

    def test_acquisition_is_not_inspection_or_approval(self):
        result = self.acquire()
        manifest = DS.load(result['manifest_path'])
        self.assertEqual(manifest['sha256'], hashlib.sha256(self.pdf).hexdigest())
        self.assertEqual(manifest['inspected_pages'], {})
        self.assertNotIn('approved', str(manifest))
        inspected = DS.inspect(result['manifest_path'], [1])
        self.assertIn('Keep CIN near VIN', inspected['pages'][0]['text'])
        self.assertTrue(Path(inspected['pages'][0]['image_path']).is_file())
        self.assertIn('1', DS.load(result['manifest_path'])['inspected_pages'])

    def test_stale_pdf_and_bad_pages_are_refused(self):
        result = self.acquire()
        with self.assertRaisesRegex(ValueError, 'page'):
            DS.inspect(result['manifest_path'], [2])
        Path(result['pdf_path']).write_bytes(self.pdf + b'changed')
        with self.assertRaisesRegex(ValueError, 'hash'):
            DS.load(result['manifest_path'])

    def test_concurrent_inspections_merge_distinct_pages(self):
        path = Path(self.acquire()['manifest_path'])
        barrier = Barrier(2, timeout=5)
        folders = []

        def extract(pdf, folder, pages):
            folders.append(Path(folder))
            barrier.wait()
            number, = pages
            image = Path(folder) / f'page-{number}.png'
            image.write_bytes(f'image {number}'.encode())
            return {'page_count': 2, 'pages': [{'page': number, 'text': f'page {number}', 'image_path': str(image)}]}

        with patch.object(DS, '_extract', side_effect=extract), ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda number: DS.inspect(path, [number]), (1, 2)))
        self.assertEqual(set(DS.load(path)['inspected_pages']), {'1', '2'})
        self.assertEqual(len(set(folders)), 2)
        self.assertTrue(all(Path(result['pages'][0]['image_path']).is_file() for result in results))

    def test_malformed_and_oversize_are_refused(self):
        for raw in [b'<html>login required</html>', b'%PDF-' + b'x' * DS.MAX_BYTES]:
            with self.subTest(size=len(raw)), self.assertRaises(ValueError):
                self.acquire(raw)

    def test_private_urls_and_unlisted_redirects_are_refused(self):
        for url in ['http://vendor.example/x', 'https://user:pw@vendor.example/x',
                    'https://127.0.0.1/x', 'https://other.example/x']:
            with self.subTest(url=url), self.assertRaises(ValueError):
                DS.validate_url(url, ['vendor.example'])
        with patch('socket.getaddrinfo', return_value=[(2, 1, 6, '', ('10.0.0.1', 443))]):
            with self.assertRaisesRegex(ValueError, 'public'):
                DS.validate_url('https://vendor.example/x', ['vendor.example'])


if __name__ == '__main__':
    unittest.main()
