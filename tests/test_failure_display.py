"""主页计数、错误分类与剪贴板内容的离线验证。"""
import unittest
from unittest.mock import Mock, patch

from app import App, author_summary, failure_reason


class FailureDisplayTests(unittest.TestCase):
    def test_counts_are_not_error_codes(self):
        for n in (352, 403, 404, 412, 429):
            error = f'主页只取得 {n}/{n+2} 个作品'
            self.assertEqual(failure_reason(error), error)
        for message in ('HTTP 403', 'code=-352', '接口异常(-412)', '403 Client Error: Forbidden'):
            self.assertIn('访问受限', failure_reason(message))
        self.assertIn('限流', failure_reason('HTTP 429'))
        self.assertIn('404', failure_reason('HTTP 404'))

    def test_only_listed_work_is_pending(self):
        stats = dict(total=32, listed=30, success=10, skipped=10, processed=10,
                     downloaded=0, failed=0, excluded=20, total_known=True, missing=2)
        text = author_summary(stats)
        self.assertIn('未获取链接 2', text)
        self.assertNotIn('待处理', text)
        self.assertIn('待处理 1', author_summary(dict(stats, excluded=19)))
        self.assertNotIn('未获取链接', author_summary(dict(stats, missing=0, limited=True)))

    def test_copy_all_or_one_author_excludes_retry_and_duplicate_urls(self):
        ui = App.__new__(App)
        ui.root, ui.transfer = Mock(), Mock()
        ui.row_parent = {'one': 'parent', 'two': 'second'}
        ui.row_retry_urls = {'one': 'https://v.douyin.com/profile/'}
        first, second = ('https://www.douyin.com/video/' + str(i) for i in (1, 2))
        ui.failed_works = {'one': first, 'two': second, 'direct': first}
        ui.copy_failed_links()
        ui.root.clipboard_append.assert_called_once_with(first + '\n' + second)
        ui.copy_failed_links('parent')
        ui.root.clipboard_append.assert_called_with(first)
        ui.root.reset_mock()
        with patch('app.messagebox.showinfo'):
            ui.copy_failed_links('no-links')
        ui.root.clipboard_clear.assert_not_called()
