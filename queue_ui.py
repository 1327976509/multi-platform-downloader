"""Manual selection and handoff of unfinished desktop download batches."""
from datetime import datetime
import sqlite3
import tkinter as tk
from tkinter import messagebox, ttk

from common import BASE, QUALITIES
import queue_store


def _conditions(options):
    start = f"从 {options['start_date']} 起" if options.get('start_date') else '不限日期'
    limit = f"每个主页最多 {options['limit']} 条" if options.get('limit') else '不限数量'
    quality = QUALITIES.get(options.get('quality', 'best'), '最高可用')
    mode = '增量更新' if options.get('incremental') else '常规下载'
    browser = '显示抖音浏览器' if options.get('show_browser') else '不显示抖音浏览器'
    repair = ' · 修复任务' if options.get('repairs') else ''
    return f'{start} · {limit}\n{mode}{repair} · {quality} · {browser}\n{options["output"]}'


def _resume(app, state_dir, batch):
    links, options = queue_store.load(state_dir, batch)
    if not links:
        messagebox.showinfo('队列已更新', '这批任务已处理，请重新查看队列。', parent=app.root)
        return False
    if not app.start(links, resume=options):
        if not app.process and app.retry_scope == options and batch not in app.session_ids:
            app.session_ids.append(batch)
        return False
    try:
        queue_store.consume(state_dir, [batch], links)
    except sqlite3.Error as exc:
        messagebox.showwarning('旧队列未更新', f'任务已启动，旧记录可能重复。\n{exc}', parent=app.root)
    return True


def open_queue(app):
    from desktop_theme import center_dialog

    if app.process:
        messagebox.showinfo('任务正在运行', '请等当前任务结束或停止后再恢复。', parent=app.root)
        return
    state_dir = BASE / 'state'
    try:
        batches = queue_store.list_pending(state_dir)
    except (sqlite3.Error, ValueError, OSError) as exc:
        messagebox.showerror('读取队列失败', str(exc), parent=app.root)
        return
    if not batches:
        messagebox.showinfo('恢复任务', '没有等待恢复的任务。', parent=app.root)
        return
    window = tk.Toplevel(app.root)
    window.title('恢复未完成任务')
    window.transient(app.root)
    window.configure(background='white')
    px = app.px
    body = ttk.Frame(window, padding=px(22))
    body.pack(fill='both', expand=True)
    body.columnconfigure(0, weight=1)
    body.rowconfigure(2, weight=1)
    heading = ttk.Frame(body)
    heading.grid(row=0, column=0, sticky='ew')
    ttk.Label(heading, text='恢复未完成任务', font=('Microsoft YaHei UI', 15, 'bold')).pack(side='left')
    ttk.Label(heading, text=f'共 {len(batches)} 批任务', style='Muted.TLabel').pack(side='right')
    ttk.Label(body, text='选择一批任务，按原下载条件继续。已完整保存的文件会自动跳过。',
              style='Muted.TLabel').grid(row=1, column=0, sticky='w', pady=(px(4), px(18)))
    frame = ttk.Frame(body)
    frame.grid(row=2, column=0, sticky='nsew')
    table = ttk.Treeview(frame, columns=('time', 'count', 'failed', 'output'), show='headings',
                         selectmode='browse', height=min(7, max(4, len(batches))))
    for key, title, width in [('time', '开始时间', 185), ('count', '待恢复链接', 108),
                              ('failed', '其中失败', 92), ('output', '保存位置', 330)]:
        anchor = 'center' if key in ('count', 'failed') else 'w'
        table.heading(key, text=title, anchor=anchor)
        table.column(key, width=px(width), stretch=key == 'output', anchor=anchor)
    scrollbar = ttk.Scrollbar(frame, orient='vertical', command=table.yview)
    table.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side='right', fill='y')
    table.pack(side='left', fill='both', expand=True)
    records = {}
    for batch in batches:
        date = datetime.fromtimestamp(batch['created']).strftime('%Y-%m-%d %H:%M:%S')
        row = table.insert('', 'end', values=(date, batch['count'], batch['failed'], batch['options']['output']))
        records[row] = batch
    details = ttk.Frame(body)
    details.grid(row=3, column=0, sticky='ew', pady=px(18))
    details.columnconfigure(1, weight=1)
    fields = []
    for i, caption in enumerate(('主页范围', '下载方式', '保存位置')):
        label = ttk.Label(details, text=caption, style='Muted.TLabel')
        label.grid(row=i, column=0, sticky='w', padx=(0, px(18)), pady=px(2))
        field = tk.StringVar(window)
        if i == 2:
            value = ttk.Entry(details, textvariable=field, state='readonly', width=1)
        else:
            value = ttk.Label(details, textvariable=field, anchor='w')
        value.grid(row=i, column=1, sticky='ew', pady=px(2))
        fields.append(field)
    actions = ttk.Frame(body)
    actions.grid(row=4, column=0, sticky='ew')

    def show_details(event=None):
        if table.selection():
            batch = records[table.selection()[0]]
            for field, text in zip(fields, _conditions(batch['options']).split('\n', 2)):
                field.set(text)

    def resume():
        if not table.selection():
            return
        batch = records[table.selection()[0]]
        try:
            if _resume(app, state_dir, batch['id']):
                window.destroy()
        except (sqlite3.Error, OSError, ValueError) as exc:
            messagebox.showerror('无法恢复任务', str(exc), parent=window)

    ttk.Button(actions, text='恢复所选', command=resume, style='Primary.TButton').pack(side='right')
    ttk.Button(actions, text='取消', command=window.destroy).pack(side='right', padx=px(10))
    table.bind('<<TreeviewSelect>>', show_details)
    table.selection_set(next(iter(records)))
    show_details()
    window.minsize(px(640), px(430))
    center_dialog(window, app.root)
    window.grab_set()
    return window
