import tempfile
import unittest
from unittest.mock import Mock, patch
from common import MediaSlots
from downloader import Downloader, resolve_url


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Downloader(tmp.name, browser=False, start_date='2026-10-24')
        self.d.douyin = Mock()
        self.d.post = Mock(return_value='skipped')

    @patch('downloader.event')
    def test_old_albums_need_no_detail(self, event):
        d = self.d
        rows = [dict(aweme_id=str(i), create_time=d.cutoff-1, images=[{}]) for i in range(100)]
        d.douyin.fetch_user_profile.return_value = dict(aweme_count=100)
        d.douyin.fetch_user_posts.return_value = (rows, False, 0)
        self.assertEqual(d.author('douyin', 'user'), 'filtered')
        self.assertEqual(d.author_stats['excluded'], 100)
        d.douyin.fetch_detail.assert_not_called()
        d.post.assert_not_called()

    @patch('downloader.event')
    def test_album_boundary_and_unknown_time(self, event):
        d = self.d
        rows = [dict(aweme_id=str(i), create_time=stamp, images=[{}])
                for i, stamp in enumerate([d.cutoff, 0])]
        d.douyin.fetch_user_profile.return_value = dict(aweme_count=2)
        d.douyin.fetch_user_posts.return_value = (rows, False, 0)
        detail = dict(create_time=d.cutoff, images=[{}, {}])
        d.douyin.fetch_detail.return_value = detail
        d.author('douyin', 'user')
        self.assertEqual(d.douyin.fetch_detail.call_count, 1)
        self.assertEqual([c.args[2] for c in d.post.call_args_list], [None, detail])

    def test_shortlink_stops_before_final_page(self):
        for path in ('/video/BV123?p=2', '/opus/456'):
            target = 'https://www.bilibili.com' + path
            session = Mock()
            session.get.return_value = Mock(status_code=302, headers={'Location': target})
            self.assertEqual(resolve_url(session, 'https://b23.tv/test', 'bilibili'), target)
            self.assertEqual(session.get.call_count, 1)

    def test_parallelism_increases_under_load_and_falls_on_errors(self):
        slots = MediaSlots()
        for _ in range(4):
            n = slots.acquire()
            slots.acquire()
            slots.release(n, 1, 200000)
            slots.release(n, 1, 200000)
        self.assertEqual(slots.limit, 3)
        slots.release(slots.acquire(), 1, 0)
        self.assertEqual(slots.limit, 1)
        for _ in range(8):
            slots.release(slots.acquire(), 1, 200000)
        self.assertEqual(slots.limit, 1)
        self.assertEqual(slots.active, 0)
