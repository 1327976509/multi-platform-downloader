"""Desktop history, file verification and duplicate report."""
import os
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, scrolledtext

from common import QUALITIES
from desktop_theme import center_dialog
from media_library import BAD, DEEP, DUP, ERROR, EXTERNAL, OK, ScanCancelled, scan


def open_library(app):
    window = getattr(app, 'library_window', None)
    if window is not None and window.winfo_exists() and not window.matches_output():
        window.destroy()
    if window is None or not window.winfo_exists():
        window = LibraryWindow(app)
        app.library_window = window
    window.lift()
    window.focus_set()
    return window


def repair_plan(rows):
    targets = {}
    qualities = set()
    for row in rows:
        if row.status == BAD and row.url:
            targets[row.url] = row.damaged
            qualities.add(row.quality or 'best')
    if not targets:
        raise ValueError('请先选中标有“需补下”的记录。')
    if len(qualities) > 1:
        raise ValueError('请选择相同画质的记录，分批补下。')
    quality = qualities.pop()
    if quality not in QUALITIES:
        raise ValueError('记录中的画质无法识别，请复制链接后手动下载。')
    return targets, quality


class LibraryWindow(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title('下载记录与检查')
        self.transient(app.root)
        px = app.px
        width = min(px(1030), self.winfo_screenwidth() - px(44))
        height = min(px(710), self.winfo_screenheight() - px(66))
        self.geometry(f'{width}x{height}')
        self.minsize(min(px(690), width), min(px(490), height))
        self.configure(bg='white')
        self.directory = Path(app.output.get()).expanduser().resolve()
        self.records = []
        self.mode = 'quick'
        self.running = False
        self.query = tk.StringVar(self)
        self.filter = tk.StringVar(self, '全部状态')
        self.message = tk.StringVar(self)
        self.counts = tk.StringVar(self)
        self.events = queue.SimpleQueue()
        self.stop = threading.Event()
        self.render_job = None
        self.search_job = None
        self.protocol('WM_DELETE_WINDOW', self.destroy)
        self.bind('<Destroy>', lambda e: self.stop.set() if e.widget is self else None)

        body = ttk.Frame(self, padding=px(22))
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        top = ttk.Frame(body)
        top.grid(row=0, column=0, sticky='ew')
        top.columnconfigure(0, weight=1)
        self.heading = ttk.Label(top, text='下载记录与检查', font=('Microsoft YaHei UI', 15, 'bold'))
        self.heading.grid(row=0, column=0, sticky='w')
        self.refresh = ttk.Button(top, text='刷新记录', command=lambda: self.start_scan('quick'))
        self.refresh.grid(row=0, column=1)
        self.duplicates = ttk.Button(top, text='查找重复', command=lambda: self.start_scan('duplicates'))
        self.duplicates.grid(row=0, column=2, padx=px(8))
        self.deep = ttk.Button(top, text='深度检查', style='Primary.TButton', command=lambda: self.start_scan('deep'))
        self.deep.grid(row=0, column=3)
        self.cancel = ttk.Button(top, text='取消检查', style='Stop.TButton', command=self.stop.set)
        self.cancel.grid(row=0, column=3)
        self.path_label = ttk.Label(body, text=str(self.directory), width=1, style='Muted.TLabel', anchor='w')
        self.path_label.grid(row=1, column=0, sticky='ew', pady=(px(4), px(18)))
        filters = ttk.Frame(body)
        filters.grid(row=2, column=0, sticky='ew', pady=(0, px(12)))
        filters.columnconfigure(0, weight=1)
        ttk.Label(filters, textvariable=self.counts, width=1, anchor='w',
                  font=('Microsoft YaHei UI', 10, 'bold')).grid(row=0, column=0, sticky='ew')
        ttk.Label(filters, text='搜索', style='Muted.TLabel').grid(row=0, column=1)
        search = ttk.Entry(filters, textvariable=self.query, width=18)
        search.grid(row=0, column=2, padx=px(8))
        self.bind('<Control-f>', lambda e: search.focus_set())
        self.status_filter = ttk.Combobox(filters, state='readonly', width=9, textvariable=self.filter)
        self.status_filter.grid(row=0, column=3)
        self.query.trace_add('write', self.search_changed)
        self.filter.trace_add('write', self.search_changed)

        table = ttk.Frame(body)
        table.grid(row=3, column=0, sticky='nsew')
        self.table = ttk.Treeview(table, show='headings', height=2,
                                  columns=('saved', 'type', 'name', 'quality', 'size', 'status'))
        for col, name, width in [('saved', '记录时间', 155), ('type', '平台', 96),
                                 ('name', '媒体文件', 300), ('quality', '画质偏好', 112),
                                 ('size', '文件数 / 大小', 135), ('status', '检查结果', 100)]:
            alignment = 'w' if col == 'name' else 'center'
            self.table.heading(col, text=name, anchor=alignment)
            self.table.column(col, width=px(width), anchor=alignment, stretch=col == 'name', minwidth=px(60))
        for tag, color in [(BAD, '#bf4149'), (EXTERNAL, '#798191'), (ERROR, '#9b6509'),
                           (DEEP, '#197051'), (DUP, '#285bd8')]:
            self.table.tag_configure(tag, foreground=color)
        bar = ttk.Scrollbar(table, command=self.table.yview)
        self.table.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        self.table.pack(side='left', fill='both', expand=True)
        self.table.bind('<<TreeviewSelect>>', self.show_details)
        self.table.bind('<Control-c>', self.copy_links)
        self.table.bind('<Double-1>', self.open_folder)
        self.table.bind('<Configure>', self.fit_columns)
        self.empty = ttk.Frame(table)
        illustration = getattr(app.root, 'desktop_images', {}).get('empty')
        self.illustration = ttk.Label(self.empty, image=illustration) if illustration else None
        self.empty_title = ttk.Label(self.empty, font=('Microsoft YaHei UI', 11, 'bold'))
        self.empty_title.pack()
        self.empty_hint = ttk.Label(self.empty, style='Muted.TLabel')
        self.empty_hint.pack(pady=(px(4), 0))
        self.hint = ttk.Label(body, textvariable=self.message, anchor='w', width=1, style='Muted.TLabel')
        self.hint.grid(row=4, column=0, sticky='ew', pady=(px(8), px(12)))
        bottom = ttk.Frame(body)
        bottom.grid(row=5, column=0, sticky='ew')
        self.report_title = ttk.Label(bottom, text='检查报告', font=('Microsoft YaHei UI', 11, 'bold'))
        self.report_title.pack(side='left')
        self.repair = ttk.Button(bottom, text='补下所选异常', style='Primary.TButton', command=self.repair_selected)
        self.repair.pack(side='right')
        self.copy = ttk.Button(bottom, text='复制链接', command=self.copy_links)
        self.copy.pack(side='right', padx=px(8))
        self.folder = ttk.Button(bottom, text='打开文件夹', command=self.open_folder)
        self.folder.pack(side='right')
        self.detail = scrolledtext.ScrolledText(body, width=1, height=4, relief='flat', wrap='word', state='disabled',
                                                font=('Microsoft YaHei UI', 9), bg='#f5f7fb', fg='#33435b',
                                                highlightthickness=0, padx=px(12), pady=px(9))
        self.detail.grid(row=6, column=0, sticky='ew', pady=(px(10), 0))
        self.compact = None
        self.bind('<Configure>', self.fit_height)
        self.fit_columns()
        self.update_controls()
        self.start_scan('quick')
        center_dialog(self, app.root)

    def fit_height(self, event):
        if event.widget is not self:
            return
        px = self.app.px
        compact = event.height < px(580)
        if self.compact != compact:
            self.compact = compact
            self.detail.configure(height=2 if compact else 4)
            self.path_label.grid_configure(pady=(px(2), px(6)) if compact else (px(4), px(18)))
            self.hint.grid_configure(pady=px(4) if compact else (px(8), px(12)))

    def fit_columns(self, event=None):
        # Hide secondary fields on narrow windows. They remain in the report.
        width = event.width if event else self.table.winfo_width()
        if self.illustration:
            if self.table.winfo_height() >= self.app.px(200):
                self.illustration.pack(before=self.empty_title, pady=(0, self.app.px(8)))
            else:
                self.illustration.pack_forget()
        if self.mode == 'duplicates':
            columns = ('name', 'size', 'status')
        elif width < self.app.px(670):
            columns = ('type', 'name', 'size', 'status')
        elif width < self.app.px(820):
            columns = ('saved', 'type', 'name', 'size', 'status')
        else:
            columns = ('saved', 'type', 'name', 'quality', 'size', 'status')
        if self.table['displaycolumns'] != columns:
            self.table.configure(displaycolumns=columns)
            # Tk can keep the file column at its previous width when another
            # column reappears, clipping the status at the right edge.
            fixed = sum(self.table.column(c, 'width') for c in columns if c != 'name')
            self.table.column('name', width=max(self.app.px(60), width - fixed - self.app.px(4)))

    def update_controls(self):
        rows = self.selection()
        duplicates = self.mode == 'duplicates'
        self.refresh.configure(text='返回记录' if duplicates else '刷新记录',
                               state='disabled' if self.running else 'normal')
        self.duplicates.configure(text='重新查重' if duplicates else '查找重复',
                                  state='disabled' if self.running else 'normal')
        if self.running:
            self.deep.grid_remove()
            self.cancel.grid()
        else:
            self.cancel.grid_remove()
            if duplicates:
                self.deep.grid_remove()
            else:
                self.deep.configure(text='检查所选' if rows else '深度检查')
                self.deep.grid()
        self.copy.configure(state='normal' if any(r.url for r in rows) else 'disabled')
        if duplicates:
            self.copy.pack_forget()
            self.repair.pack_forget()
        elif not self.copy.winfo_manager():
            self.repair.pack(side='right', before=self.folder)
            self.copy.pack(side='right', before=self.folder, padx=self.app.px(8))
        local = rows and rows[0].files and rows[0].status != EXTERNAL
        self.folder.configure(state='normal' if local else 'disabled')
        repairable = not self.running and any(r.status == BAD for r in rows)
        self.repair.configure(state='normal' if repairable else 'disabled')

    def empty_state(self, title, hint):
        self.empty_title.configure(text=title)
        self.empty_hint.configure(text=hint)
        self.empty.place(relx=0.5, rely=0.5, y=self.app.px(17), anchor='center')

    def start_scan(self, mode):
        if self.running:
            return
        selected = None
        if mode == 'deep':
            if self.mode == 'duplicates':
                messagebox.showinfo('检查下载记录', '请返回记录后再进行深度检查。', parent=self)
                return
            selected = {row.receipt_id for row in self.selection()} or None
            if not selected and not messagebox.askyesno('深度检查', '将解码此目录中全部记录的本地媒体，'
                                                         '可能需要较长时间，可随时取消。继续吗？', parent=self):
                return
        self.stop.clear()
        self.running = True
        self.update_controls()
        task = {'quick': '正在核对下载记录', 'deep': '正在解码媒体', 'duplicates': '正在比对文件内容'}[mode]
        self.message.set(task + '…')
        if not self.records:
            self.empty_state(task, '检查期间可随时取消')
            self.report('正在读取当前目录，检查结果将在此显示。')

        directory, events, stop = self.directory, self.events, self.stop

        def work():
            last = 0

            def progress(text):
                nonlocal last
                if time.monotonic() - last > 0.12:
                    last = time.monotonic()
                    events.put(('progress', text))

            try:
                result = list(scan(directory, mode, stop, progress, selected))
                result.sort(key=lambda row: row.size if mode == 'duplicates' else row.saved, reverse=True)
                events.put(('done', (mode, result, selected)))
            except ScanCancelled:
                events.put(('error', '检查已取消，保留原列表。'))
            except Exception as exc:
                events.put(('error', f'检查中止 · {exc}'))

        threading.Thread(target=work, daemon=True).start()
        self.after(80, self.poll_scan)

    def poll_scan(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                self.after(80, self.poll_scan)
                return
            if kind == 'progress':
                self.message.set(value)
                continue
            self.running = False
            if kind == 'error':
                self.update_controls()
                if not self.records:
                    self.empty_state('检查未完成', '可重新发起检查')
                    self.report(value)
                self.message.set(value)
                return
            self.mode, records, selected = value
            if selected:
                by_id = {r.receipt_id: r for r in records}
                self.records = [by_id.get(r.receipt_id, r) for r in self.records]
                self.filter.set('全部状态')
                self.message.set(f'已解码检查 {len(records)} 条所选记录。')
            else:
                self.records = records
                self.query.set('')
                self.filter.set('全部状态')
                if self.mode == 'duplicates':
                    self.message.set('每行一组相同文件，大小按单份计算。查重不会删除文件。')
                else:
                    self.message.set('深度检查会解码所选媒体，未选择时可检查全部。')
            self.heading.configure(text='重复文件报告' if self.mode == 'duplicates' else '下载记录与检查')
            self.status_filter.configure(values=('全部状态', DUP, ERROR) if self.mode == 'duplicates'
                                         else ('全部状态', BAD, ERROR, EXTERNAL, OK, DEEP))
            self.fit_columns()
            self.render()
            return

    def search_changed(self, *_):
        if self.search_job:
            self.after_cancel(self.search_job)
        self.search_job = self.after(180, self.render)

    def render(self):
        if self.search_job:
            self.after_cancel(self.search_job)
            self.search_job = None
        if self.render_job:
            self.after_cancel(self.render_job)
            self.render_job = None
        self.table.delete(*self.table.get_children())
        self.empty.place_forget()
        term, state = self.query.get().strip().casefold(), self.filter.get()
        shown = [i for i, r in enumerate(self.records)
                 if state in ('全部状态', r.status)
                 and (not term or term in ' '.join([r.url, r.saved, r.platform, *map(str, r.files),
                                                    *r.notes]).casefold())]
        if self.mode == 'duplicates':
            copies = sum(len(self.records[i].files) for i in shown if self.records[i].status == DUP)
            groups = sum(self.records[i].status == DUP for i in shown)
            self.counts.set(f'{groups} 组重复 · {copies} 个文件')
        else:
            failed = sum(self.records[i].status == BAD for i in shown)
            scope = f'{len(shown)} / {len(self.records)}' if term or state != '全部状态' else str(len(shown))
            self.counts.set(f'{scope} 条记录 · {failed} 条需补下')
        if not shown:
            if self.records:
                self.empty_state('没有匹配的记录', '请更换关键词或选择“全部状态”')
            elif self.mode == 'duplicates':
                self.empty_state('未找到重复文件', '当前目录中没有内容相同的媒体')
            else:
                self.empty_state('暂无下载记录', '下载完成后，点击“刷新记录”查看')
        self.show_details()

        def insert(offset):
            self.render_job = None
            for i in shown[offset:offset+180]:
                r = self.records[i]
                name = r.files[0].name if r.files else r.notes[0]
                if r.status == DUP:
                    name = f'{len(r.files)} 份 · {name}'
                size = f'{r.size/1048576:.1f} MB' if r.size >= 1048576 else f'{r.size/1024:.1f} KB'
                self.table.insert('', 'end', iid=str(i), tags=(r.status,),
                                  values=(r.saved, r.platform, name, QUALITIES.get(r.quality, '—'),
                                          f'{len(r.files)} / {size}', r.status))
            if offset+180 < len(shown):
                self.render_job = self.after(5, insert, offset+180)
        insert(0)

    def selection(self):
        return [self.records[int(i)] for i in self.table.selection()]

    def report(self, text):
        self.detail.configure(state='normal')
        self.detail.delete('1.0', 'end')
        self.detail.insert('end', text)
        self.detail.configure(state='disabled')

    def show_details(self, *_):
        self.update_controls()
        rows = self.selection()
        self.report_title.configure(text='文件位置' if self.mode == 'duplicates' else '检查报告')
        if rows:
            row = rows[0]
            lines = [f'已选 {len(rows)} 条，以下为首条详情'] if len(rows) > 1 else []
            lines.append(' · '.join(filter(None, (row.status, row.platform, row.saved, QUALITIES.get(row.quality)))))
            self.report('\n'.join([*lines, *row.notes, *([row.url] if row.url else []), *map(str, row.files)]))
        elif self.mode == 'duplicates':
            self.report('选择一组查看全部文件路径和 SHA-256 校验值。')
        elif self.records:
            self.report('选择记录查看链接和保存位置。大小相符仅表示与记录一致，旧记录时间取自回执修改日期。')
        else:
            self.report('仅检查当前目录。若已更换保存位置，可从主窗口切换目录后重新打开。')

    def copy_links(self, *_):
        urls = list(dict.fromkeys(r.url for r in self.selection() if r.url))
        if urls:
            self.clipboard_clear()
            self.clipboard_append('\n'.join(urls))
        self.message.set(f'已复制 {len(urls)} 条链接' if urls else '请选择带有链接的下载记录。')

    def open_folder(self, *_):
        rows = self.selection()
        if not rows or not rows[0].files or rows[0].status == EXTERNAL:
            self.message.set('请选择当前目录的文件记录。')
            return
        try:
            folder = rows[0].files[0].parent.resolve()
            if not folder.is_relative_to(self.directory.resolve()) or not folder.is_dir():
                raise OSError('记录目录已不存在或已迁移')
            os.startfile(folder)
        except OSError as exc:
            self.message.set(str(exc))

    def matches_output(self):
        try:
            return self.directory == Path(self.app.output.get()).expanduser().resolve()
        except (OSError, ValueError, RuntimeError):
            return False

    def repair_selected(self):
        if self.running or self.app.process:
            self.message.set('请等待当前检查或下载结束。')
            return
        if not self.matches_output():
            self.message.set('保存位置已变更，请重开下载记录。')
            return
        try:
            targets, quality = repair_plan(self.selection())
        except ValueError as exc:
            self.message.set(str(exc))
            return
        self.app.start(list(targets), repairs=targets, quality=quality)
        if self.app.process:
            self.destroy()
