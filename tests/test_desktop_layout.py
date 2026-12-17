"""Exercise the real Tk widgets without reading user settings or opening network sessions."""
import tempfile
import tkinter as tk
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import app


class DesktopLayoutTests(TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patcher = patch.object(app, 'BASE', Path(folder.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = tk.Tk()
        self.root.attributes('-alpha', 0)
        self.addCleanup(self.root.destroy)
        self.errors = []
        self.root.report_callback_exception = lambda *exc: self.errors.append(exc)
        self.ui = app.App(self.root, check_login=False)
        self.root.update()

    def tearDown(self):
        self.assertFalse(self.errors)

    def test_small_window_log_and_link_input(self):
        ui = self.ui
        self.root.geometry(f'{ui.px(920)}x{ui.px(720)}')
        self.root.update()
        self.assertTrue(ui.empty.winfo_ismapped())
        self.assertFalse(ui.log.winfo_ismapped())
        ui.log_button.invoke()
        self.root.update()
        self.assertTrue(ui.log.winfo_ismapped())
        self.assertGreaterEqual(ui.table.winfo_height(),ui.px(72))
        self.assertTrue(ui.progress.winfo_ismapped())
        with patch.object(self.root, 'clipboard_get', return_value='https://www.douyin.com/video/123'):
            ui.paste_button.invoke()
            ui.paste_button.invoke()
        self.root.update()
        self.assertEqual(ui.link_count.get(), '1 个链接')
        self.assertFalse(ui.placeholder.winfo_ismapped())
        ui.input.insert('end','\nmore'*100)
        self.root.update()
        self.assertTrue(ui.input_scroll.winfo_ismapped())
        ui.input.delete('1.0','end')
        self.root.update()
        self.assertFalse(ui.input_scroll.winfo_ismapped())
        self.assertEqual(ui.link_count.get(),'0 个链接')

    def test_actions_and_account_state(self):
        ui = self.ui
        ui.show_account(dict(state='logged_out',platform='douyin',checked_at='15:00'))
        ui.account_button.invoke()
        self.root.update()
        self.assertEqual(ui.accounts['douyin']['label'].cget('text'),'未登录')
        ui.account_window.destroy()
        ui.show_account(dict(state='logged_in',platform='douyin',checked_at='15:10',account='测试账号'))
        ui.process = object()
        ui.set_busy(True)
        self.root.update()
        self.assertFalse(ui.start_button.winfo_ismapped())
        self.assertTrue(ui.stop_button.winfo_ismapped() and ui.pause_button.winfo_ismapped())
        ui.account_button.invoke()
        self.root.update()
        self.assertIn('测试账号',ui.accounts['douyin']['label'].cget('text'))
        self.assertTrue(all(b.instate(['disabled']) for b in ui.login_buttons))
        ui.failed=['demo']
        ui.process = None
        ui.set_busy(False)
        self.root.update()
        self.assertTrue(ui.retry_button.winfo_ismapped())
        self.assertTrue(ui.start_button.winfo_ismapped())
        self.assertFalse(ui.pause_button.winfo_ismapped())
        self.assertTrue(all(not b.instate(['disabled']) for b in ui.login_buttons))

    def test_pick_date_and_spinbox(self):
        ui = self.ui
        self.assertTrue(ui.date_button.instate(['disabled']))
        ui.date_filter.invoke()
        ui.date_button.invoke()
        self.root.update()
        dialog = self.root.grab_current()
        self.assertEqual(dialog.title(),'选择开始日期')
        dialog.destroy()
        spin = ui.limit_box
        x,y = spin.winfo_width()-ui.px(15),ui.px(12)
        self.assertIn('uparrow',spin.identify(x,y))
        spin.event_generate('<ButtonPress-1>',x=x,y=y)
        spin.event_generate('<ButtonRelease-1>',x=x,y=y)
        self.root.update()
        self.assertEqual(ui.limit.get(),'1')
