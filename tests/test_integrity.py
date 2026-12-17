import tempfile
import unittest
import requests
from pathlib import Path
from unittest.mock import Mock, patch

from common import download_file, download_media_batch, media_receipt, reusable_file, MediaSlots
from downloader import Downloader
from engines.douyin.douyin_dl import DouyinDownloader


class IntegrityTest(unittest.TestCase):
    url = 'https://www.douyin.com/video/12345'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.worker = Downloader(tmp.name, browser=False)
        dy = self.worker.douyin = DouyinDownloader.__new__(DouyinDownloader)
        dy.output_dir = tmp.name
        dy.max_retries = dy.timeout = 1
        dy.get_video_urls = Mock(return_value=(['https://example.invalid/v'], 100))
        dy.session = self.session = Mock()
        resp = self.session.get.return_value
        resp.status_code = 200
        resp.headers = {'Content-Type': 'video/mp4', 'Content-Length': '1000'}
        resp.iter_content.side_effect = lambda *_: iter([b'x'*1000])
        self.detail = {'author': {'nickname': 'demo'}, 'create_time': 1740000000, 'video': {}}

    def post(self):
        return self.worker.post('douyin', self.url, self.detail)

    def test_truncation_preserves_original_and_repairs(self):
        self.assertEqual(self.post(), 'done')
        path = next(self.folder.rglob('*.mp4'))
        path.write_bytes(b'X')
        self.assertFalse(self.worker.completed(self.url))
        self.assertEqual(self.post(), 'done')
        self.assertEqual(path.stat().st_size, 1000)
        self.assertEqual(next(self.folder.rglob('*.original-*')).read_bytes(), b'X')
        self.assertEqual(self.post(), 'skipped')
        self.assertEqual(self.session.get.call_count, 2)
        self.assertFalse(list(self.folder.rglob('*.verified')))

    def test_missing_cover_reuses_body(self):
        self.detail['video']['cover'] = {'url_list': ['https://example.invalid/cover']}
        resp = self.session.get.return_value
        self.session.get.side_effect = [resp, RuntimeError('timeout'), resp]
        with self.assertRaisesRegex(RuntimeError, '封面'):
            self.post()
        self.assertFalse(self.worker.completed(self.url))
        self.assertEqual(self.post(), 'done')
        self.assertEqual(self.session.get.call_count, 3)
        self.assertEqual(len(self.worker.receipt_files(self.url)), 2)
        next(self.folder.rglob('*.jpg')).unlink()
        self.session.get.side_effect = [resp]
        self.post()
        self.assertEqual(self.session.get.call_args.args[0], 'https://example.invalid/cover')

    def test_existing_direct_link_needs_no_session(self):
        self.post()
        with patch.object(self.worker, 'engine', side_effect=AssertionError('初始化网络会话')):
            self.assertEqual(self.worker.run(self.url), 'skipped')

    def test_receipt_rejects_missing_or_zero_file(self):
        p = self.folder / 'A-20250220052000.jpg'
        p.write_bytes(b'x')
        q = self.folder / 'B-20250220052000.jpg'
        for exists in (False, True):
            if exists:
                q.touch()
            with self.assertRaises(RuntimeError):
                self.worker.save_receipt(self.url, [('a', p), ('b', q)])

    def test_parallel_album_reuses_verified_siblings_and_repairs_gap(self):
        from common import set_file_time
        import json
        slots = MediaSlots()
        stamp = 1740000000
        paths = [(self.folder / f'photo-20250220052000-{i:02d}a.jpg').resolve() for i in (1,2,3)]
        for p in (paths[0],paths[2]):
            p.write_bytes(b'full')
            set_file_time(p, stamp)
        self.worker.receipt(self.url).write_text(json.dumps(dict(url=self.url,
            files=[(str(paths[i]), 4) for i in (0,2)])),encoding='utf-8')
        self.assertFalse(self.worker.completed(self.url))
        tasks = [('https://example.invalid/' + str(i), p) for i,p in enumerate(paths)]
        def album(*args):
            with requests.Session() as session:
                output = download_media_batch(session, tasks, stamp)
            return [('image',p) for p in output]
        self.worker.download_post = album
        with patch('common._MEDIA_SLOTS',slots), patch.object(requests.Session, 'get',
                return_value=self.session.get.return_value) as fetch:
            self.assertEqual(self.post(),'done')
            self.assertEqual(fetch.call_count,1)
            self.assertEqual(fetch.call_args.args[0],tasks[1][0])
        self.assertTrue(self.worker.completed(self.url))
        self.assertEqual(slots.active,0)

    def test_failed_repair_does_not_replace_target(self):
        p = self.folder / 'x.mp4'
        p.write_bytes(b'old')
        with media_receipt([(str(p), 999)]):
            self.assertFalse(reusable_file(p))
            with self.assertRaises(RuntimeError):
                download_file(self.session, 'https://example.invalid/v', p, max_retries=1, expected_size=999)
        self.assertEqual(p.read_bytes(), b'old')

    def test_retry_plan(self):
        self.worker.author_stats = dict(complete=True, limited=False, failed=1)
        self.worker.failed_posts = ['work']
        self.assertEqual(self.worker.retry_urls('profile'), ['work'])
        self.worker.author_stats.update(complete=False)
        self.assertEqual(self.worker.retry_urls('profile'), ['profile'])
        self.worker.author_stats.update(complete=True, failed=2)
        self.assertEqual(self.worker.retry_urls('profile'), ['profile'])

    def test_shorter_response_cannot_replace_old_receipt(self):
        self.detail['video']['cover'] = {'url_list': ['https://example.invalid/cover']}
        self.post()
        next(self.folder.rglob('*.jpg')).unlink()
        self.detail['video'].clear()
        with self.assertRaisesRegex(RuntimeError, '少于原记录'):
            self.post()
        self.assertEqual(len(self.worker.receipt_files(self.url)), 2)

    def test_resume_checks_version_and_range(self):
        p = self.folder / 'a.mp4'
        resp = self.session.get.return_value
        resp.headers['ETag'] = '"demo"'
        resp.iter_content.side_effect = lambda *_: iter([b'a'*400])
        url = 'https://example.invalid/a'
        with self.assertRaisesRegex(RuntimeError, '不完整'):
            download_file(self.session, url, p, max_retries=1)
        resp.status_code = 206
        resp.headers.update({'Content-Range': 'bytes 400-999/1000', 'Content-Length': '600'})
        resp.iter_content.side_effect = lambda *_: iter([b'b'*600])
        download_file(self.session, url, p, max_retries=1)
        self.assertEqual(self.session.get.call_args.kwargs['headers']['Range'], 'bytes=400-')
        self.assertEqual(p.read_bytes(), b'a'*400 + b'b'*600)
