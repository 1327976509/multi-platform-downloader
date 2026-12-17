import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import threading
import time

from common import check_cancel, Cancelled, reusable_file
from downloader import Downloader
from subscriptions import load, save, author_url
from transfers import TransferMeter


class FeatureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.url = 'https://www.douyin.com/video/1'
        self.video = self.root / 'movie-20251213052000.mp4'
        self.video.write_bytes(b'ASDF')
        self.worker = Downloader(self.root)
        self.worker.save_receipt(self.url, [('movie', self.video)])

    def test_incremental_skips_archived_without_spending_limit(self):
        w = Downloader(self.root, incremental=True, max_posts=1)
        self.video.unlink()
        self.assertFalse(w.completed(self.url))
        w.douyin = Mock()
        w.douyin.fetch_user_profile.return_value = dict(aweme_count=3)
        w.douyin.fetch_user_posts.return_value = ([dict(aweme_id=str(i)) for i in (1,2,3)], False, 0)
        w.post = Mock(return_value='done')
        with patch('downloader.sleep'):
            w.author('douyin', 'author')
        self.assertEqual(w.author_stats['known'], 1)
        self.assertEqual(w.author_stats['downloaded'], 1)
        self.assertEqual(w.post.call_args.args[1], 'https://www.douyin.com/video/2')

    def test_repair_same_size_with_valid_sibling(self):
        thumb = self.root / 'movie-20251213052000-cover.jpg'
        thumb.write_bytes(b'JPEG')
        files = [('video', self.video), ('cover', thumb)]
        self.worker.save_receipt(self.url, files)
        w = Downloader(self.root, repairs={self.url: [str(self.video)]})
        def repair(*args):
            self.assertFalse(reusable_file(self.video))
            self.assertTrue(reusable_file(thumb))
            self.video.write_bytes(b'good')
            return files
        w.download_post = repair
        w.engine = Mock()
        self.assertEqual(w.run(self.url), 'done')
        self.assertEqual(self.video.read_bytes(), b'good')

    def test_quality_isolation_and_album_sharing(self):
        url = 'https://www.douyin.com/video/2'
        image = self.root / 'album-20251213052000-01a.jpg'
        image.write_bytes(b'JPEG')
        self.worker.save_receipt(url, [('image',image)])
        with patch.dict(os.environ, DOWNLOADER_QUALITY='720'):
            w = Downloader(self.root)
            self.assertTrue(w.completed(url))
            self.assertFalse(w.completed(self.url))
            v = self.root / 'movie-q720-20251213052000.mp4'
            v.write_bytes(b'720')
            w.save_receipt(self.url, [('video',v)])
            self.assertTrue(w.completed(self.url))
            self.assertNotEqual(w.receipt(self.url), self.worker.receipt(self.url))
            self.assertEqual(json.loads(w.receipt(self.url).read_text(encoding='utf-8'))['quality'], '720')
            self.assertTrue(self.worker.completed(self.url))

    def test_subscription_store_and_validation(self):
        p = self.root / 'state' / 'subscriptions.json'
        self.assertEqual(load(p), {})
        item = author_url('https://m.bilibili.com/space/123?share=1')
        save(p, {item:'作者',author_url('https://www.douyin.com/user/test?from=1'):'作者二'})
        self.assertEqual(load(p), {'https://space.bilibili.com/123':'作者','https://www.douyin.com/user/test':'作者二'})
        for link in (self.url,'https://www.douyin.com/user/abc?modal_id=12','https://example.invalid/'):
            with self.assertRaises(ValueError):
                author_url(link)

    def test_integrated_subscription_update(self):
        from app import author_summary
        worker = Downloader(self.root, incremental=True)
        worker.douyin = Mock()
        worker.douyin.fetch_user_profile.return_value = {'aweme_count':1}
        worker.douyin.fetch_user_posts.return_value = ([dict(aweme_id='1',images=[{}])],False,0)
        self.assertEqual(worker.author('douyin','example'),'done')
        self.assertEqual(worker.author_stats['homepage'],'https://www.douyin.com/user/example')
        self.assertIn('历史已下 1',author_summary(worker.author_stats))
        self.assertNotIn('待处理',author_summary(worker.author_stats))
        worker.douyin.fetch_detail.assert_not_called()

    def test_pause_resume_and_stop(self):
        stop = self.root / 'stop'
        pause = self.root / 'pause'
        outcome = []
        def run():
            try:
                check_cancel()
                outcome.append('resumed')
            except Cancelled:
                outcome.append('cancelled')
        with patch.dict(os.environ, DOWNLOADER_STOP_FILE=str(stop)):
            for final in ('resumed','cancelled'):
                pause.touch()
                t = threading.Thread(target=run,daemon=True)
                t.start()
                time.sleep(0.06)
                self.assertTrue(t.is_alive())
                if final == 'resumed':
                    pause.unlink()
                else:
                    stop.touch()
                t.join(2)
                self.assertEqual(outcome[-1],final)

    def test_transfer_meter(self):
        with patch('transfers.time.monotonic',return_value=0):
            meter = TransferMeter()
            meter.next_link(1,3)
        with patch('transfers.time.monotonic',return_value=10):
            event = dict(file='first',bytes=1048576,total=4194304,speed=1048576)
            meter.update(event)
            text = meter.update(dict(event,file='second'))
            self.assertIn('2.00 MB/s',text)
            self.assertIn('剩余约 3 秒',text)
            self.assertIn('20 秒', text)
            self.assertIn('1.00 MB/s',meter.update(dict(event,finished=True)))
