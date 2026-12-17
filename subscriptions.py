"""Local author bookmarks. Updating is an explicit action using the usual queue."""
import json
import os
from urllib.parse import urlsplit
import re
import tkinter as tk
from tkinter import ttk, messagebox
from common import BASE, PLATFORMS, extract_links, platform_for
from downloader import bili_space_match, canonical_url


def author_url(link):
    platform = platform_for(link)
    if platform == 'bilibili' and (match := bili_space_match(link)):
        return 'https://space.bilibili.com/' + match[1]
    if platform == 'douyin':
        url = canonical_url(link)
        if re.fullmatch(r'/user/[A-Za-z0-9_-]+', urlsplit(url).path):
            return url
    raise ValueError('请粘贴 B 站空间或抖音作者主页完整链接。短链可先在主窗口解析后选中主页行。')


def save(path, items):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def load(path):
    if not path.is_file():
        return {}
    records = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(records, dict) or not all(isinstance(name, str) for name in records.values()):
        raise ValueError('订阅记录格式异常')
    return {author_url(url): name for url, name in records.items()}


def open_subscriptions(app):
    from desktop_theme import center_dialog

    path = BASE / 'state' / 'subscriptions.json'
    try:
        records = load(path)
    except (OSError, ValueError) as exc:
        messagebox.showerror('无法打开订阅', str(exc), parent=app.root)
        return
    window = tk.Toplevel(app.root)
    window.title('作者订阅')
    window.transient(app.root)
    window.configure(background='white')
    px = app.px
    body = ttk.Frame(window, padding=px(22))
    body.pack(fill='both', expand=True)
    body.columnconfigure(0, weight=1)
    body.rowconfigure(3, weight=1)
    heading = ttk.Frame(body)
    heading.grid(row=0, column=0, sticky='ew')
    ttk.Label(heading, text='作者订阅', font=('Microsoft YaHei UI', 15, 'bold')).pack(side='left')
    count = ttk.Label(heading, style='Muted.TLabel')
    count.pack(side='right')
    ttk.Label(body, text='手动更新沿用主窗口的保存位置、日期、数量和画质，只下载没有完成记录的作品。',
              style='Muted.TLabel', wraplength=px(560)).grid(row=1, column=0, sticky='w', pady=(px(4), px(18)))
    row = ttk.Frame(body)
    row.grid(row=2, column=0, sticky='ew')
    row.columnconfigure(0, weight=1)
    title = tk.StringVar(window)
    address = tk.StringVar(window)
    for col, (label, var, width) in enumerate([('主页链接', address, 24), ('备注（可选）', title, 14)]):
        ttk.Label(row, text=label).grid(row=0, column=col, sticky='w', pady=(0, px(6)))
        entry = ttk.Entry(row, textvariable=var, width=width)
        entry.grid(row=1, column=col, sticky='ew', padx=(0, px(12)))
    frame = ttk.Frame(body)
    frame.grid(row=3, column=0, sticky='nsew', pady=px(18))
    table = ttk.Treeview(frame, columns=('name', 'platform', 'url'), show='headings', height=7)
    for key, label, width in [('name', '备注', 150), ('platform', '平台', 105), ('url', '主页链接', 460)]:
        table.heading(key, text=label, anchor='w')
        table.column(key, width=px(width), stretch=key == 'url')
    bar = ttk.Scrollbar(frame, command=table.yview)
    table.configure(yscrollcommand=bar.set)
    bar.pack(side='right', fill='y')
    table.pack(fill='both', expand=True)
    empty = ttk.Frame(table)
    ttk.Label(empty, text='还没有订阅作者', font=('Microsoft YaHei UI', 11, 'bold')).pack()
    ttk.Label(empty, text='在上方粘贴 B 站空间或抖音作者主页的完整链接。', style='Muted.TLabel').pack(pady=(px(6), 0))

    def render():
        table.delete(*table.get_children())
        for url, name in records.items():
            table.insert('', 'end', iid=url, values=(name, PLATFORMS[platform_for(url)], url))
        count.configure(text=f'共 {len(records)} 位作者')
        if records:
            empty.place_forget()
        else:
            empty.place(relx=0.5, rely=0.5, y=px(16), anchor='center')
        update_all.configure(state='normal' if records else 'disabled')
        select()

    def select(event=None):
        state = 'normal' if table.selection() else 'disabled'
        remove_selected.configure(state=state)
        update_selected.configure(state=state)
        if len(table.selection()) == 1:
            url = table.selection()[0]
            address.set(url)
            title.set(records[url])

    def commit(changed):
        try:
            save(path, changed)
        except OSError as exc:
            messagebox.showerror('无法保存订阅', str(exc), parent=window)
            return
        records.clear()
        records.update(changed)
        address.set('')
        title.set('')
        render()

    def add():
        try:
            links = extract_links(address.get())
            if len(links) != 1:
                raise ValueError('请每次添加一位作者。')
            url = author_url(links[0])
        except ValueError as exc:
            messagebox.showinfo('检查主页链接', str(exc), parent=window)
            return
        commit({**records, url: title.get().strip() or url.split('/')[-1]})

    def remove():
        chosen = set(table.selection())
        if chosen and messagebox.askyesno('移除订阅', f'移除所选 {len(chosen)} 位作者的订阅？已下载文件将保留。', parent=window):
            commit({url: name for url, name in records.items() if url not in chosen})

    def update(links):
        if app.process:
            messagebox.showinfo('任务正在运行', '请在当前任务结束后更新。', parent=window)
        elif not links:
            messagebox.showinfo('没有作者', '请先添加或选择要更新的作者。', parent=window)
        elif app.start(list(links), incremental=True):
            window.destroy()

    ttk.Button(row, text='添加 / 保存', command=add).grid(row=1, column=2)
    bottom = ttk.Frame(body)
    bottom.grid(row=4, column=0, sticky='ew')
    remove_selected = ttk.Button(bottom, text='移除所选', command=remove)
    remove_selected.pack(side='left')
    update_all = ttk.Button(bottom, text='更新全部', style='Primary.TButton', command=lambda: update(records))
    update_all.pack(side='right')
    update_selected = ttk.Button(bottom, text='更新所选', command=lambda: update(table.selection()))
    update_selected.pack(side='right', padx=px(10))
    table.bind('<<TreeviewSelect>>', select)
    render()
    selection = app.table.selection()
    if len(selection) == 1:
        raw = app.table.set(selection[0], 'url')
        address.set(app.row_stats.get(selection[0], {}).get('homepage', raw))
    elif len(links := extract_links(app.input.get('1.0', 'end'))) == 1:
        address.set(links[0])
    title.set(records.get(address.get(), ''))
    window.minsize(px(640), px(400))
    center_dialog(window, app.root)
    window.grab_set()
    return window
