"""Run the actual desktop -> worker -> SQLite flow with a synthetic completed post."""
import json
import shutil
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import app
from downloader import Downloader
import queue_store
import queue_ui
import subscriptions


class DesktopFlowTest(unittest.TestCase):
    def test_stop_resume_cached_post_without_network(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        # No engines or credentials are copied. An accidental network initialization
        # fails at import before any request could be sent.
        for name in ('common.py', 'downloader.py', 'queue_store.py'):
            shutil.copyfile(app.BASE/name, base/name)
        root = tk.Tk()
        root.attributes('-alpha', 0)
        self.addCleanup(root.destroy)
        errors = []
        root.report_callback_exception = lambda *exc: errors.append(exc)
        def until(test):
            deadline = time.monotonic() + 10
            while not test() and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertFalse(errors)
            self.assertTrue(test())

        state = base/'state'
        url = 'https://www.douyin.com/video/1'
        out = base/'downloads'
        worker = Downloader(out)
        media = out/'test-20261011080900.mp4'
        media.write_bytes(b'synthetic')
        worker.save_receipt(url, [('video',media)])
        (base/'settings.json').write_text(json.dumps({'filter_date':True}),encoding='utf-8')
        with patch.object(app,'BASE',base), patch.object(subscriptions,'BASE',base):
            ui = app.App(root,check_login=False)
            root.update()
            self.assertFalse(ui.filter_date.get())
            self.assertEqual(str(ui.date_entry['state']),'disabled')
            self.assertTrue(ui.detail_button.winfo_ismapped())
            self.assertTrue(ui.table.winfo_ismapped())
            root.geometry(f'{ui.px(920)}x{ui.px(720)}')
            root.update()
            self.assertTrue(ui.progress.winfo_ismapped())
            self.assertGreaterEqual(ui.detail_button.winfo_width(),ui.detail_button.winfo_reqwidth())
            self.assertGreater(ui.table.winfo_height(),ui.px(60))
            win = subscriptions.open_subscriptions(ui)
            win.withdraw()
            win.destroy()
            ui.filter_date.set(True)
            ui.start_date.set('2026-10-01')
            launch = ui.launch
            def hold(args):
                ui.stop_file.with_name('pause').touch()
                started = launch(args)
                ui.paused = True
                return started
            with patch.object(ui, 'launch', hold):
                self.assertTrue(ui.start([url]))
            batch = ui.session_dir.name
            self.assertNotIn('filter_date',json.loads((base/'settings.json').read_text(encoding='utf-8')))
            self.assertEqual(queue_store.load(state,batch)[0],[url])
            ui.stop()
            until(lambda: ui.process is None)
            self.assertEqual(ui.table.set(ui.url_rows[url],'status'),'已停止')
            ui.filter_date.set(False)
            with patch.object(ui, 'launch', hold):
                self.assertTrue(queue_ui._resume(ui,state,batch))
            self.assertEqual(ui.retry_scope['start_date'],'2026-10-01')
            self.assertFalse(ui.filter_date.get())
            ui.toggle_pause()
            until(lambda: ui.process is None)
            self.assertEqual(ui.table.set(ui.url_rows[url],'status'),'已存在')
            self.assertEqual(queue_store.pending_count(state),0)
            self.assertEqual(media.read_bytes(),b'synthetic')
            self.assertFalse(errors)
