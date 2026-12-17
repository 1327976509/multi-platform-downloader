"""抖音主页分页和补查的离线回归，禁止真实请求与媒体写入。"""
import tempfile
import unittest
from unittest.mock import Mock, patch

from downloader import Cancelled, Downloader, IncompleteAuthorError, date_cutoff


START = date_cutoff('2026-10-24')
VIDEO = 'https://www.douyin.com/video/'


def page(*ids, cursor=0):
    # 负数用于模拟日期范围外的作品，正数恰好在日期边界上。
    posts = [{'aweme_id': str(abs(i)), 'create_time': START - int(i < 0)} for i in ids]
    return posts, bool(cursor), cursor


class AuthorListingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.worker = Downloader(folder.name, browser=False, start_date='2026-10-24')
        self.worker.post = Mock(return_value='skipped')
        self.worker.douyin = Mock(_browser=None, browser_fallback=False)
        self.requests = []
        self.events = []
        for name, replacement in [('sleep', lambda seconds: None), ('print', lambda *a, **k: None),
                                  ('event', lambda **data: self.events.append(data))]:
            p = patch('downloader.' + name, replacement, create=True)
            p.start()
            self.addCleanup(p.stop)

    def download(self, total, *pages):
        responses = iter(pages)

        def fetch_user_posts(sec_uid, max_cursor=0, count=50):
            self.assertEqual(sec_uid, 'uid')
            self.requests.append((max_cursor, count))
            result = next(responses)
            if isinstance(result, BaseException):
                raise result
            return result

        self.worker.douyin.fetch_user_profile.return_value = {'aweme_count': total}
        self.worker.douyin.fetch_user_posts = fetch_user_posts
        return self.worker.author('douyin', 'uid')

    def test_recheck_passes_overlapping_pages_and_processes_only_new_ids(self):
        status = self.download(4, page(1, 2, 3), page(1, 2, cursor=7), page(3, 4))
        self.assertEqual(status, 'done')
        self.assertEqual([cursor for cursor, _ in self.requests], [0, 0, 7])
        self.assertNotEqual(self.requests[0][1], self.requests[1][1])
        self.assertEqual([c.args[1] for c in self.worker.post.call_args_list],
                         [VIDEO + str(i) for i in range(1, 5)])
        self.assertEqual(self.worker.author_stats['missing'], 0)
        self.assertEqual(self.worker.author_stats['recovered'], 1)
        self.assertTrue(self.worker.author_stats['complete'])

    def test_unresolved_count_is_not_a_download_failure(self):
        snapshot = page(*range(1, 11), *range(-11, -31, -1))
        with self.assertRaises(IncompleteAuthorError):
            self.download(32, snapshot, snapshot)
        self.assertEqual(len(self.requests), 2)
        stats = self.worker.author_stats
        self.assertEqual((stats['listed'], stats['skipped'], stats['excluded']), (30, 10, 20))
        self.assertEqual((stats['failed'], stats['missing'], stats['complete']), (0, 2, False))
        self.assertFalse(any(e['status'] == 'post_failed' for e in self.events))

    def test_reaching_limit_skips_recheck(self):
        self.worker.max_posts = 1
        self.download(4, page(1, 2))
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.worker.post.call_count, 1)
        self.assertTrue(self.worker.author_stats['limited'])
        self.assertEqual(self.worker.author_stats['missing'], 0)

    def test_unreached_limit_does_not_hide_shortfall(self):
        self.worker.max_posts = 10
        with self.assertRaises(IncompleteAuthorError):
            self.download(3, page(1), page(1, 2))
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.worker.author_stats['missing'], 1)

    def test_recovered_posts_still_obey_date_and_emit_real_failure_url(self):
        self.worker.post.side_effect = ['skipped', RuntimeError('媒体请求失败')]
        with self.assertRaises(IncompleteAuthorError):
            self.download(4, page(1), page(1, -2, 3))
        stats = self.worker.author_stats
        self.assertEqual((stats['processed'], stats['excluded'], stats['failed'], stats['missing']),
                         (2, 1, 1, 1))
        failed = [e['url'] for e in self.events if e['status'] == 'post_failed']
        self.assertEqual(failed, [VIDEO + '3'])
        self.assertEqual(self.worker.failed_posts, failed)

    def test_cancel_during_recheck_is_propagated(self):
        with self.assertRaises(Cancelled):
            self.download(2, page(1), Cancelled())
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.worker.post.call_count, 1)

    def test_recheck_stalled_cursor_preserves_count_and_error(self):
        with self.assertRaisesRegex(IncompleteAuthorError, '分页未前进'):
            self.download(3, page(1), page(1, cursor=9), page(1, 2, cursor=9))
        self.assertEqual(self.worker.author_stats['missing'], 1)
        self.assertEqual(self.worker.author_stats['failed'], 0)
        self.assertEqual(self.worker.post.call_count, 2)

    def test_recheck_request_error_is_preserved(self):
        with self.assertRaisesRegex(IncompleteAuthorError, 'HTTP 429'):
            self.download(3, page(1), RuntimeError('HTTP 429'))
        self.assertEqual(self.worker.author_stats['missing'], 2)
        self.assertFalse(self.worker.author_stats['complete'])
