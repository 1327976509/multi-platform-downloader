"""High-DPI desktop UI; network and downloads never run on the Tk thread."""
import calendar
import ctypes
import json
import os
import queue
import sqlite3
import queue_store
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, scrolledtext, ttk
from common import BASE, PLATFORMS, LOGIN_PLATFORMS, QUALITIES, extract_links, platform_for
from transfers import TransferMeter
from desktop_theme import BLUE, BG, INK, LINE, MUTED, FONT, install, center_dialog

STATUS = {'waiting': '等待', 'running': '下载中', 'done': '已完成', 'known': '历史已下',
          'skipped': '已存在', 'failed': '失败', 'partial': '未取全', 'cancelled': '已停止', 'filtered': '日期内无作品'}
RETRYABLE = {'失败', '部分失败', '未取全', '未完成', '已停止'}
TRANSFER_MODE = '媒体自适应并行 · 1–4 个'


def author_summary(stats):
    total = '总计' if stats.get('total_known') else '已发现'
    text = (f"{total} {stats['total']} · 成功 {stats['success']}"
            f"（新下载 {stats['downloaded']} / 已存在 {stats['skipped']}） · 失败 {stats['failed']}")
    if stats.get('excluded'):
        text += f" · 日期排除 {stats['excluded']}"
    if stats.get('missing'):
        text += f" · 未获取链接 {stats['missing']}"
    if stats.get('recovered'):
        text += f" · 复核补回 {stats['recovered']}"
    if stats.get('known'):
        text += f" · 历史已下 {stats['known']}"
    pending = max(0, stats['listed'] - stats['processed'] - stats['excluded'] - stats.get('known', 0))
    if pending and not stats.get('limited'):
        text += f' · 待处理 {pending}'
    if stats.get('limited'):
        text += ' · 已达设置上限'
    return text


def failure_reason(error):
    # A post count such as 352/354 is not an HTTP or API error code.
    match = re.search(r'(?:\bHTTP(?:/\d(?:\.\d)?)?|\b(?:status_)?code|错误码|状态码)\s*[:=：]?\s*(-?\d{3})(?![\d/])'
                      r'|\b(\d{3}) (?:(?:Client|Server) Error|Forbidden|Not Found|Too Many Requests)\b'
                      r'|(?<![\d/])(-352|-412)(?![\d/])', error, re.I)
    code = next((v for v in match.groups() if v), '') if match else ''
    if code == '404':
        return '源站返回 404：资源不存在或不可用，可稍后重试'
    if code == '429':
        return '请求被限流，请等待降速后重试'
    if code in ('403', '412', '-412', '-352', '352'):
        return '访问受限，请检查登录状态；如有验证码需手动完成'
    if 'timeout' in error.lower() or 'timed out' in error.lower():
        return '网络请求超时，请检查连接后重试'
    return error.splitlines()[0] if error else ''


def enable_high_dpi():
    if os.name == 'nt':
        try:
            if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except (AttributeError, OSError):
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()


class App:
    def __init__(self, root, check_login=True):
        self.root = root
        self.scale = root.winfo_fpixels('1i') / 96
        self.px = lambda n: round(n * self.scale)
        root.title('多平台下载器')
        width = min(self.px(1160), root.winfo_screenwidth() - self.px(50))
        height = min(self.px(880), root.winfo_screenheight() - self.px(65))
        root.geometry(f'{width}x{height}')
        root.minsize(min(self.px(920), width), min(self.px(720), height))
        root.configure(bg=BG)
        self.process = None
        self.messages = queue.Queue(maxsize=8192)
        self.links, self.failed = [], []
        self.closing = False
        self.stop_file = self.session_dir = None
        self.mode = 'download'
        self.login_platform = None
        self.running_item = None
        self.event_items = {}
        self.url_rows = {}
        self.row_stats, self.row_errors, self.row_parent = {}, {}, {}
        self.parent_failed_urls, self.row_retry_urls = {}, {}
        self.author_retry_urls = {}
        self.retry_scope = None
        self.session_ids = []
        self.paused = False
        self.failed_works = {}
        self.link_entry = None
        self.account_checks = set()
        self.account_generation = {p: 0 for p in LOGIN_PLATFORMS}
        self.login_verified = False
        settings = {}
        try:
            settings = json.loads((BASE / 'settings.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
        self.output = tk.StringVar(value=settings.get('output', str(BASE / 'downloads')))
        self.limit = tk.StringVar(value=str(settings.get('limit', 0)))
        self.show_browser = tk.BooleanVar(value=settings.get('show_browser', False))
        self.filter_date = tk.BooleanVar(value=False)
        self.incremental = tk.BooleanVar(value=False)
        self.quality = tk.StringVar(value=QUALITIES.get(settings.get('quality'), QUALITIES['best']))
        self.start_date = tk.StringVar(value=settings.get('start_date', date.today().isoformat()))
        self.status = tk.StringVar(value='准备就绪')
        self.transfer = tk.StringVar(value='等待下载 · ' + TRANSFER_MODE)
        self.summary = tk.StringVar(value='')
        self.show_log = tk.BooleanVar(value=False)
        self.icons = install(root, self.scale)
        self.accounts = {}
        for key in LOGIN_PLATFORMS:
            self.accounts[key] = dict(state=tk.StringVar(value='正在校验…' if check_login else '尚未校验'),
                                      hint=tk.StringVar(value='正在检查登录信息' if check_login else '点击登录或校验'),
                                      data=None)
        self.account_window = None
        self.login_buttons = []
        self.compact = False
        self.short = False
        self.build_header()
        self.body = tk.Frame(root, bg=BG, padx=self.px(24), pady=self.px(20))
        self.body.pack(fill='both', expand=True)
        self.composer = tk.Frame(self.body, bg=BG)
        self.composer.pack(fill='x', pady=(0,self.px(16)))
        self.composer.columnconfigure(0, weight=1)
        self.build_composer()
        self.build_settings()
        self.build_tasks()
        self.refresh_queue()
        self.append_log('准备就绪。主页默认下载全部可访问作品，日期按北京时间计算，包含所选当天。\n')
        self.input.bind('<<Modified>>', self.input_changed)
        root.bind('<Configure>', self.resize_layout)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.poll_job = root.after(100, self.poll)
        root.bind('<Destroy>', self.cancel_poll, add='+')
        if check_login:
            root.after(250, self.refresh_accounts)

    def cancel_poll(self, event):
        if event.widget is self.root:
            self.root.after_cancel(self.poll_job)

    def build_header(self):
        px = self.px
        self.header = tk.Frame(self.root, bg='white', padx=px(26), pady=px(15))
        self.header.pack(fill='x')
        top = self.header
        ttk.Label(top, image=self.icons['logo']).pack(side='left')
        ttk.Label(top, text='多平台下载器', font=(FONT, 15, 'bold')).pack(side='left', padx=px(11))
        tk.Frame(self.root, height=1, bg=LINE).pack(fill='x')
        def nav(label, icon, callback):
            button = ttk.Button(top, style='Nav.TButton', text=label, image=self.icons[icon],
                                compound='left', command=callback)
            button.pack(side='right', padx=px(2))
            return button
        self.account_button = nav('平台账号', 'accounts', self.open_accounts)
        tk.Frame(top, width=1, height=px(21), bg=LINE).pack(side='right', padx=px(9))
        self.queue_button = nav('恢复队列', 'queue', self.open_queue)
        nav('下载记录与检查', 'history', self.open_library)
        nav('作者订阅', 'authors', self.open_subscriptions)

    def section(self, parent, icon, text):
        row = ttk.Frame(parent)
        row.pack(fill='x')
        ttk.Label(row, image=self.icons[icon]).pack(side='left', padx=(0, self.px(8)))
        ttk.Label(row, text=text, style='Title.TLabel').pack(side='left')
        return row

    def build_composer(self):
        px = self.px
        left = self.link_panel = ttk.Frame(self.composer, style='Panel.TFrame', padding=(px(21),px(17)))
        left.grid(row=0,column=0,sticky='nsew',padx=(0,px(16)))
        title = self.section(left, 'link', '添加链接')
        self.link_count = tk.StringVar(value='0 个链接')
        ttk.Label(title, textvariable=self.link_count, style='Muted.TLabel').pack(side='left',padx=px(12))
        ttk.Button(title, text='导入 TXT', image=self.icons['file'], compound='left',
                   command=self.import_text,style='Quiet.TButton').pack(side='right')
        ttk.Button(title, text='清空', command=lambda: self.input.delete('1.0','end'),
                   style='Quiet.TButton').pack(side='right',padx=px(4))
        box = ttk.Frame(left, style='Input.TFrame',padding=px(12))
        box.pack(fill='both', expand=True,pady=(px(12),px(14)))
        text_area = tk.Frame(box,bg='#f8faff')
        self.input = tk.Text(text_area, height=4, width=1, font=(FONT,11), bg='#f8faff', fg=INK,
                             insertbackground=BLUE, highlightthickness=0, borderwidth=0, wrap='word',
                             undo=True, selectbackground='#cbd9ff', selectforeground=INK)
        def focus(active):
            color = '#f9fbff' if active else '#f8faff'
            box.configure(style='Focused.TFrame' if active else 'Input.TFrame')
            self.input.configure(bg=color)
            self.placeholder.configure(bg=color)
        self.input.bind('<FocusIn>', lambda _: focus(True))
        self.input.bind('<FocusOut>', lambda _: focus(False))
        self.input.bind('<Control-Return>', self.start_from_keyboard)
        self.placeholder = tk.Label(self.input, text='在此粘贴作品链接、作者主页或分享文字，可一次添加多条',
                                    fg='#8190a9',bg='#f8faff',font=(FONT,10), anchor='w',bd=0)
        self.placeholder.place(x=px(2),y=px(2),relwidth=0.98)
        self.placeholder.bind('<Button-1>',lambda _: self.input.focus_set())
        self.input.bind('<FocusIn>',lambda _: self.placeholder.place_forget(),add='+')
        self.input.bind('<FocusOut>',lambda _: self.update_placeholder(),add='+')
        self.paste_button = ttk.Button(box,text='粘贴链接',image=self.icons['paste'],compound='left',
                                      command=self.paste_links,style='Tint.TButton')
        self.paste_button.pack(side='bottom',anchor='w',pady=(px(5),0))
        text_area.pack(fill='both',expand=True)
        self.input.pack(fill='both', expand=True)
        self.input_scroll = ttk.Scrollbar(text_area, command=self.input.yview)
        def scroll(first,last):
            self.input_scroll.set(first,last)
            if float(first)>0 or float(last)<1:
                if not self.input_scroll.winfo_manager():
                    self.input_scroll.pack(side='right',fill='y',before=self.input)
            elif self.input_scroll.winfo_manager():
                self.input_scroll.pack_forget()
        self.input.configure(yscrollcommand=scroll)
        destination = ttk.Frame(left)
        destination.pack(fill='x')
        ttk.Label(destination, image=self.icons['folder']).pack(side='left',padx=(0,px(7)))
        ttk.Label(destination, text='保存到').pack(side='left')
        ttk.Button(destination, text='打开', command=self.open_output, style='Link.TButton').pack(side='right')
        ttk.Button(destination, text='更改', command=self.choose_output,style='Quiet.TButton').pack(side='right')
        ttk.Entry(destination, textvariable=self.output,width=1, font=(FONT,10)).pack(side='left',fill='x',expand=True,padx=px(10))
        actions = ttk.Frame(left)
        actions.pack(fill='x', pady=(px(17),0))
        self.start_button = ttk.Button(actions, text='开始下载', image=self.icons['download'],compound='left',
                                       style='Primary.TButton', command=self.start)
        self.start_button.pack(side='right')
        self.stop_button = ttk.Button(actions, text='停止', command=self.stop, style='Stop.TButton')
        self.pause_button = ttk.Button(actions, text='暂停', command=self.toggle_pause)
        self.platform_row = ttk.Frame(actions)
        self.platform_row.pack(side='left')
        for name, color in [('哔哩哔哩','#ed638f'), ('抖音','#243248'), ('微信公众号','#16ae70')]:
            tk.Label(self.platform_row,text='●',font=('Segoe UI',9),bg='white',fg=color).pack(side='left')
            label = ttk.Label(self.platform_row, text=name,style='Muted.TLabel',cursor='hand2')
            label.pack(side='left',padx=(px(3),px(14)))
            label.bind('<Button-1>',lambda _: self.open_accounts())

    def start_from_keyboard(self, event):
        self.start()
        return 'break'

    def paste_links(self):
        try:
            value = self.root.clipboard_get()
        except tk.TclError:
            self.transfer.set('剪贴板中没有可粘贴的文字')
            return
        if value.strip():
            current = self.input.get('1.0','end-1c')
            self.input.insert('end', ('\n' if current and not current.endswith('\n') else '') + value.strip())
            self.input.see('end')
            self.input.focus_set()

    def update_placeholder(self):
        if self.input.compare('end-1c','==','1.0') and self.root.focus_get() != self.input:
            self.placeholder.place(x=self.px(2), y=self.px(2), relwidth=0.98)
        else:
            self.placeholder.place_forget()

    def build_settings(self):
        px = self.px
        side = self.settings_panel = ttk.Frame(self.composer,style='Panel.TFrame',padding=(px(21),px(17)))
        side.grid(row=0,column=1,sticky='nsew')
        self.section(side,'settings','下载设置')
        row = ttk.Frame(side)
        row.pack(fill='x',pady=(px(14),px(12)))
        ttk.Label(row,text='视频画质').pack(side='left')
        self.quality_box = ttk.Combobox(row,textvariable=self.quality,values=list(QUALITIES.values()),
                                        width=15,state='readonly',font=(FONT,10))
        self.quality_box.pack(side='right')
        tk.Frame(side,bg=LINE,height=1).pack(fill='x')
        line = ttk.Frame(side)
        line.pack(fill='x',pady=(px(12),px(8)))
        ttk.Label(line,text='主页下载范围',font=(FONT,10,'bold')).pack(side='left')
        ttk.Label(line,text='不影响单条链接',style='Muted.TLabel').pack(side='right',padx=(px(52),0))
        row = ttk.Frame(side)
        row.pack(fill='x')
        ttk.Label(row,text='最多作品').pack(side='left')
        ttk.Label(row,text='0 为全部',style='Muted.TLabel').pack(side='right')
        self.limit_box = ttk.Spinbox(row,from_=0,to=100000,textvariable=self.limit,width=6,font=(FONT,10))
        self.limit_box.pack(side='right',padx=px(9))
        row = ttk.Frame(side)
        row.pack(fill='x',pady=(px(9),px(6)))
        self.date_filter = ttk.Checkbutton(row,text='  起始日期',variable=self.filter_date,command=self.toggle_date)
        self.date_filter.pack(side='left')
        self.date_button = ttk.Button(row,image=self.icons['calendar'],command=self.choose_date,style='Quiet.TButton')
        self.date_button.pack(side='right',padx=(px(3),0))
        self.date_entry = ttk.Entry(row,textvariable=self.start_date,width=11,font=(FONT,10))
        self.date_entry.pack(side='right',padx=(px(14),0))
        self.toggle_date()
        ttk.Checkbutton(side,text='  仅下载新增作品',variable=self.incremental).pack(anchor='w')
        ttk.Label(side,text='已有下载记录的作品移走后也会跳过',style='Muted.TLabel').pack(anchor='w',padx=(px(24),0))
        tk.Frame(side,bg=LINE,height=1).pack(fill='x',pady=(px(11),px(8)))
        ttk.Checkbutton(side,text='  显示抖音浏览器窗口',variable=self.show_browser).pack(anchor='w')

    def build_tasks(self):
        px = self.px
        panel = self.tasks_panel = ttk.Frame(self.body, style='Panel.TFrame', padding=(px(20),px(14)))
        panel.pack(fill='both', expand=True)
        title = self.section(panel,'list','下载任务')
        ttk.Label(title, textvariable=self.summary,style='Muted.TLabel').pack(side='left',padx=px(12))
        def action(label,callback,style='Quiet.TButton'):
            return ttk.Button(title,text=label,command=callback,style=style,state='disabled')
        self.detail_button = action('查看详情', self.show_selected_detail)
        self.copy_button = action('复制所选', self.copy_selected_link)
        self.retry_button = action('重试失败与未取全', self.retry, 'Link.TButton')
        self.retry_selected_button = action('重试所选', self.retry_selected)
        self.copy_failures_button = action('复制失败链接', self.copy_failed_links)
        self.detail_button.pack(side='right')
        self.copy_button.pack(side='right')
        bottom = ttk.Frame(panel)
        bottom.pack(side='bottom',fill='x')
        self.progress = ttk.Progressbar(bottom,mode='determinate')
        self.progress.pack(fill='x',pady=(px(7),px(10)))
        footer = ttk.Frame(bottom)
        footer.pack(fill='x')
        self.log_button = ttk.Button(footer,text='展开日志',command=self.toggle_log,style='Quiet.TButton')
        self.log_button.pack(side='right')
        status = ttk.Frame(footer)
        status.pack(side='left',fill='x', expand=True)
        ttk.Label(status,textvariable=self.status,anchor='w',font=(FONT,10)).pack(fill='x')
        ttk.Label(status,textvariable=self.transfer,style='Muted.TLabel',anchor='w').pack(fill='x',pady=(px(3),0))
        self.log_holder = ttk.Frame(bottom)
        self.log = tk.Text(self.log_holder,height=4,width=1,state='disabled',bg='#f4f7fc',fg='#46566d',
                           font=(FONT,9),wrap='word',relief='flat',highlightthickness=0,bd=0,padx=px(12),pady=px(7))
        log_bar = ttk.Scrollbar(self.log_holder,command=self.log.yview)
        self.log.configure(yscrollcommand=log_bar.set)
        log_bar.pack(side='right',fill='y')
        self.log.pack(fill='both',expand=True)
        self.table_frame = ttk.Frame(panel)
        self.table_frame.pack(fill='both',expand=True,pady=(px(10),0))
        self.table = ttk.Treeview(self.table_frame,columns=('platform','url','status','detail'),
                                  show='headings',height=2)
        for column,label,width in [('platform','平台',110), ('url','下载链接',328),
                                   ('status','状态',110), ('detail','作品统计与失败原因',420)]:
            align = 'center' if column in ('platform','status') else 'w'
            self.table.heading(column,text=label,anchor=align)
            self.table.column(column,width=px(width),minwidth=px(82),anchor=align,stretch=align=='w')
        for tag,color in [('done','#13825c'),('skipped','#23856c'),('failed','#c63d54'),
                          ('partial','#a6660c'),('running',BLUE),('filtered',MUTED),('known',MUTED)]:
            self.table.tag_configure(tag,foreground=color)
        self.table_bar = ttk.Scrollbar(self.table_frame,command=self.table.yview)
        self.table.configure(yscrollcommand=self.scroll_table)
        self.table.pack(fill='both',expand=True)
        self.empty = ttk.Frame(self.table_frame)
        self.empty_icon = ttk.Label(self.empty,image=self.icons['empty'])
        self.empty_text = ttk.Label(self.empty,text='暂无下载任务',font=(FONT,11,'bold'),foreground='#536683')
        self.empty_text.pack()
        self.empty_hint = ttk.Label(self.empty,text='添加链接并开始下载后，可在这里查看进度',style='Muted.TLabel')
        self.empty_hint.pack(pady=(px(4),0))
        self.table.bind('<Configure>',self.resize_table)
        self.table.bind('<<TreeviewSelect>>',self.update_retry_selection)
        self.table.bind('<Control-c>',self.copy_selected_link)
        self.table.bind('<Double-1>',self.show_selected_detail)
        self.table.bind('<Button-3>',self.show_row_menu)
        self.row_menu = tk.Menu(self.root,tearoff=False)
        self.row_menu.add_command(label='复制链接', command=self.copy_selected_link)
        self.row_menu.add_command(label='查看详情 / 失败原因',command=self.show_selected_detail)

    def scroll_table(self,first,last):
        self.table_bar.set(first,last)
        if float(first)>0 or float(last)<1:
            if not self.table_bar.winfo_manager():
                self.table_bar.pack(side='right',fill='y',before=self.table)
        elif self.table_bar.winfo_manager():
            self.table_bar.pack_forget()

    def resize_table(self, event):
        if self.links:
            self.empty.place_forget()
            return
        if event.height < self.px(66):
            self.empty.place_forget()
            return
        if event.height >= self.px(175):
            self.empty_icon.pack(before=self.empty_text,pady=(0,self.px(8)))
        else:
            self.empty_icon.pack_forget()
        if event.height >= self.px(95):
            self.empty_hint.pack(pady=(self.px(4),0))
        else:
            self.empty_hint.pack_forget()
        self.empty.place(relx=.5,rely=.5,y=self.px(17),anchor='center')

    def open_accounts(self):
        if self.account_window and self.account_window.winfo_exists():
            self.account_window.lift()
            return
        px = self.px
        window = self.account_window = tk.Toplevel(self.root)
        window.title('平台账号')
        window.transient(self.root)
        window.resizable(False,False)
        body = ttk.Frame(window,padding=px(22))
        body.pack(fill='both',expand=True)
        top = ttk.Frame(body)
        top.pack(fill='x',pady=(0,px(12)))
        ttk.Label(top,text='平台账号',font=(FONT,15,'bold')).pack(side='left')
        self.login_buttons = [ttk.Button(top,text='刷新登录状态',command=self.refresh_accounts)]
        self.login_buttons[0].pack(side='right')
        for platform in LOGIN_PLATFORMS:
            card = self.accounts[platform]
            tk.Frame(body,bg=LINE,height=1).pack(fill='x',pady=px(10))
            row = ttk.Frame(body)
            row.pack(fill='x',pady=px(3))
            ttk.Label(row,text=PLATFORMS[platform],font=(FONT,11,'bold')).pack(side='left')
            card['label'] = ttk.Label(row,textvariable=card['state'],foreground=self.account_color(card),wraplength=px(208))
            card['label'].pack(side='left',padx=px(16))
            for label,force,style in [('登录 / 校验',False,'Tint.TButton'),('重新登录',True,'Quiet.TButton')]:
                button = ttk.Button(row,text=label,style=style,command=lambda p=platform,f=force:self.login(p,f))
                button.pack(side='right')
                self.login_buttons.append(button)
            ttk.Label(body,textvariable=card['hint'],style='Muted.TLabel',wraplength=px(490)).pack(anchor='w')
        tk.Frame(body,bg=LINE,height=1).pack(fill='x',pady=px(14))
        ttk.Label(body,text='微信公众号',font=(FONT,11,'bold')).pack(anchor='w')
        ttk.Label(body,text='公开文章无需登录。遇到验证码时，请在浏览器中手动完成。',style='Muted.TLabel',
                  width=58).pack(anchor='w',pady=(px(6),0))
        if self.process:
            for button in self.login_buttons:
                button.configure(state='disabled')
        center_dialog(window,self.root)

    @staticmethod
    def account_color(card):
        return {'logged_in':'#13825c','unknown':'#a6660c'}.get((card['data'] or {}).get('state'),MUTED)

    def open_subscriptions(self):
        from subscriptions import open_subscriptions
        open_subscriptions(self)

    def open_queue(self):
        from queue_ui import open_queue
        open_queue(self)

    def open_library(self):
        from library_ui import open_library
        open_library(self)

    def refresh_queue(self):
        def count():
            try:
                self.messages.put(('pending', queue_store.pending_count(BASE / 'state')))
            except (OSError, sqlite3.Error) as exc:
                self.messages.put(('line', f'[恢复队列] {exc}\n'))
        threading.Thread(target=count, daemon=True).start()

    def input_changed(self, event=None):
        if self.input.edit_modified():
            self.link_count.set(f"{len(extract_links(self.input.get('1.0', 'end')))} 个链接")
            self.input.edit_modified(False)
            self.update_placeholder()

    def resize_layout(self, event):
        if event.widget is not self.root:
            return
        compact = event.height < self.px(780)
        if compact != self.compact:
            self.compact = compact
            self.body.configure(pady=self.px(10 if compact else 20))
            self.header.configure(pady=self.px(9 if compact else 15))
            self.composer.pack_configure(pady=(0,self.px(10 if compact else 16)))
        short = event.height < self.px(700)
        if short != self.short:
            self.short = short
            for panel in (self.link_panel, self.settings_panel):
                panel.configure(padding=(self.px(21),self.px(8 if short else 17)))
            self.tasks_panel.configure(padding=(self.px(20), self.px(8 if short else 14)))
            self.table_frame.pack_configure(pady=(self.px(4 if short else 10),0))
            self.input.configure(height=3 if short else 4)
        lines = max(1,min(5,(event.height - self.px(670)) // self.px(34)))
        if int(self.log.cget('height')) != lines:
            self.log.configure(height=lines)

    def toggle_log(self):
        self.show_log.set(not self.show_log.get())
        if self.show_log.get():
            self.log_holder.pack(fill='x',pady=(self.px(8),0))
            self.log_button.configure(text='收起日志')
            self.log.see('end')
        else:
            self.log_holder.pack_forget()
            self.log_button.configure(text='展开日志')

    def toggle_date(self):
        state = 'normal' if self.filter_date.get() else 'disabled'
        self.date_entry.configure(state=state)
        self.date_button.configure(state=state)

    def choose_date(self):
        try:
            selected = date.fromisoformat(self.start_date.get())
        except ValueError:
            selected = date.today()
        window = tk.Toplevel(self.root)
        window.title('选择开始日期'); window.resizable(False, False)
        window.transient(self.root)
        year, month = selected.year, selected.month
        body = ttk.Frame(window, padding=self.px(14)); body.pack()
        navigation = ttk.Frame(body); navigation.pack(fill='x')
        heading = tk.StringVar()
        grid = ttk.Frame(body); grid.pack(pady=(self.px(10), 0))
        def accept(day):
            self.start_date.set(date(year, month, day).isoformat()); window.destroy()
        def render(step=0):
            nonlocal year, month
            value = year * 12 + month - 1 + step
            year, zero_month = divmod(value, 12); month = zero_month + 1
            heading.set(f'{year} 年 {month} 月')
            for child in grid.winfo_children(): child.destroy()
            for col, text in enumerate('一二三四五六日'):
                ttk.Label(grid, text=text, anchor='center', width=4).grid(row=0, column=col, pady=self.px(4))
            for row, week in enumerate(calendar.monthcalendar(year, month), 1):
                for col, day in enumerate(week):
                    if day:
                        ttk.Button(grid, text=str(day), width=3, command=lambda d=day: accept(d),
                                   style='Primary.TButton' if date(year, month, day) == selected else 'TButton').grid(row=row, column=col, padx=1, pady=1)
        ttk.Button(navigation, text='‹', width=3, command=lambda: render(-1)).pack(side='left')
        ttk.Label(navigation, textvariable=heading, anchor='center', width=18).pack(side='left')
        ttk.Button(navigation, text='›', width=3, command=lambda: render(1)).pack(side='right')
        render()
        center_dialog(window,self.root)
        window.grab_set()

    def refresh_accounts(self, platform=None):
        from accounts import check_status
        platforms = [platform] if platform else list(LOGIN_PLATFORMS)
        for key in platforms:
            if key in self.account_checks: continue
            self.account_checks.add(key)
            self.account_generation[key] += 1
            generation = self.account_generation[key]
            self.accounts[key]['state'].set('正在校验…')
            def worker(p=key, token=generation):
                try:
                    result = check_status(p)
                except Exception:
                    result = {'platform': p, 'state': 'unknown', 'account': '', 'message': '暂时无法校验，请查看网络和依赖', 'checked_at': datetime.now().strftime('%H:%M')}
                result['_generation'] = token
                self.messages.put(('account', result))
            threading.Thread(target=worker, daemon=True).start()

    def show_account(self, result):
        platform = result['platform']; card = self.accounts[platform]
        self.account_checks.discard(platform)
        card['data'] = result
        text = {'logged_in': '已登录', 'logged_out': '未登录', 'unknown': '暂时无法校验'}[result['state']]
        if result.get('account'): text += ' · ' + result['account']
        card['state'].set(text)
        if self.account_window and self.account_window.winfo_exists():
            card['label'].configure(foreground=self.account_color(card))
        card['hint'].set('校验于 ' + result['checked_at'] + ' · ' + ('登录有效' if result['state'] == 'logged_in' else result.get('message', '')[:30]))

    def append_log(self, text):
        self.log.configure(state='normal')
        self.log.insert('end', text)
        lines = int(self.log.index('end-1c').split('.')[0])
        if lines > 2000:
            self.log.delete('1.0', f'{lines - 1500}.0')
        self.log.see('end')
        self.log.configure(state='disabled')

    def import_text(self):
        filename = filedialog.askopenfilename(filetypes=[('链接文本', '*.txt'), ('所有文件', '*.*')])
        if filename:
            try:
                content = Path(filename).read_text(encoding='utf-8-sig')
                self.input.insert('end', '\n' + content)
            except (OSError, UnicodeError) as exc:
                messagebox.showerror('读取失败', str(exc))

    def choose_output(self):
        folder = filedialog.askdirectory()
        if folder:
            self.output.set(folder)

    def open_output(self):
        try:
            path = Path(self.output.get()).expanduser().resolve()
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(path)
        except OSError as exc:
            messagebox.showerror('无法打开目录', str(exc))

    def set_busy(self, busy):
        if busy and self.mode == 'download':
            self.start_button.pack_forget()
            self.stop_button.pack(side='right')
            self.pause_button.pack(side='right',padx=self.px(8))
        else:
            self.stop_button.pack_forget()
            self.pause_button.pack_forget()
            self.start_button.pack(side='right')
        self.pause_button.configure(text='暂停', state='normal' if busy and self.mode == 'download' else 'disabled')
        self.queue_button.configure(state='disabled' if busy else 'normal')
        if not busy:
            self.paused = False
            self.refresh_queue()
        self.start_button.configure(state='disabled' if busy else 'normal')
        self.stop_button.configure(state='normal' if busy else 'disabled')
        self.retry_button.configure(state='normal' if not busy and self.failed else 'disabled')
        if not busy and self.failed:
            self.retry_button.pack(side='right')
        else:
            self.retry_button.pack_forget()
        self.update_retry_selection(busy=busy)
        if self.account_window and self.account_window.winfo_exists():
            for button in self.login_buttons:
                button.configure(state='disabled' if busy else 'normal')

    def prepare_session(self):
        self.session_dir = BASE / 'state' / str(time.time_ns())
        self.session_dir.mkdir(parents=True)
        self.stop_file = self.session_dir / 'stop'

    def start(self, links=None, preserve=False, *, resume=None, repairs=None, quality=None, incremental=None):
        if self.process:
            return
        links = links if links is not None else extract_links(self.input.get('1.0', 'end'))
        if not links:
            messagebox.showinfo('没有链接', '请先粘贴下载链接或分享文本。')
            return
        links = list(dict.fromkeys(links))
        options = self.retry_scope if preserve else resume
        if options:
            limit, start_date = options['limit'], options['start_date']
            quality, incremental = options['quality'], options['incremental']
            repairs = options.get('repairs', {})
        else:
            try:
                limit = int(self.limit.get())
                if limit < 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror('数量不正确', '请输入 0 或正整数。')
                return
            start_date = self.start_date.get().strip() if self.filter_date.get() else ''
            if start_date:
                try:
                    datetime.strptime(start_date, '%Y-%m-%d')
                except ValueError:
                    messagebox.showerror('日期不正确', '请选择有效日期，格式为 YYYY-MM-DD。')
                    return
            elif self.filter_date.get():
                messagebox.showerror('日期不正确', '请先选择开始日期。')
                return
        quality = quality or next(k for k, v in QUALITIES.items() if v == self.quality.get())
        if incremental is None:
            incremental = self.incremental.get()
        show = options['show_browser'] if options else self.show_browser.get()
        try:
            output = options['output'] if options else str(Path(self.output.get()).expanduser().resolve())
            Path(output).mkdir(parents=True, exist_ok=True)
            self.prepare_session()
            inputs = self.session_dir / 'links.txt'
            inputs.write_text('\n'.join(links), encoding='utf-8')
            if not preserve and not resume and not repairs:
                (BASE / 'settings.json').write_text(json.dumps({'output': output, 'limit': limit,
                    'show_browser': show, 'quality': quality,
                    'start_date': self.start_date.get()}, ensure_ascii=False), encoding='utf-8')
            if repairs:
                (self.session_dir / 'repairs.json').write_text(json.dumps(repairs), encoding='utf-8')
            scope = dict(output=output, limit=limit, start_date=start_date, quality=quality,
                         incremental=incremental, show_browser=show, repairs=repairs or {})
            queue_store.begin(self.session_dir, links, scope)
        except (OSError, sqlite3.Error, ValueError) as exc:
            messagebox.showerror('无法保存设置', str(exc))
            return
        self.links = list(links)
        self.empty.place_forget()
        self.failed = []
        self.event_items = {}
        if not preserve:
            self.retry_scope = scope
            self.session_ids = []
            self.table.delete(*self.table.get_children())
            self.url_rows.clear()
            self.row_stats.clear(); self.row_errors.clear(); self.row_parent.clear()
            self.parent_failed_urls.clear(); self.row_retry_urls.clear()
            self.author_retry_urls.clear()
            self.failed_works.clear()
        self.running_item = None
        for index, url in enumerate(links):
            try:
                platform = PLATFORMS[platform_for(url)]
            except ValueError:
                platform = '不支持'
            item = self.url_rows.get(url)
            if item is None:
                item = self.table.insert('', 'end', values=(platform, url, '等待'))
                self.url_rows[url] = item
            else:
                self.table.item(item, values=(platform, url, '等待', ''), tags=())
            self.row_stats.pop(item, None)
            self.row_errors.pop(item, None)
            self.parent_failed_urls.pop(item, None)
            self.author_retry_urls.pop(item, None)
            self.event_items[str(index)] = item
        self.refresh_copy_failures()
        self.progress.configure(value=0, maximum=len(links))
        self.summary.set(f'{len(links)} 个链接 · 已完成 0')
        self.transfer.set('正在重试 · 沿用原任务的主页日期与数量限制' if preserve else '正在解析链接 · ' + TRANSFER_MODE)
        args = ['downloader.py', str(inputs), '-o', output, '--max-posts', str(limit),
                '--session', str(self.session_dir), '--quality', quality]
        if incremental:
            args.append('--incremental')
        if start_date:
            args += ['--start-date', start_date]
        if show:
            args.append('--show-browser')
        self.mode = 'download'
        self.meter = TransferMeter()
        self.paused = False
        launched = self.launch(args)
        if (launched and preserve) or (not launched and (resume or preserve)):
            try:
                queue_store.consume(BASE / 'state', self.session_ids if launched else [self.session_dir.name], links)
            except (OSError, sqlite3.Error) as exc:
                self.append_log(f'[恢复队列] 旧记录可能仍在队列中 {exc}\n')
        if launched or not (resume or preserve):
            self.session_ids.append(self.session_dir.name)
        return launched

    def launch(self, args):
        env = dict(os.environ, PYTHONIOENCODING='utf-8', PYTHONUNBUFFERED='1',
                   PYTHONDONTWRITEBYTECODE='1', DOWNLOADER_STOP_FILE=str(self.stop_file))
        try:
            self.process = subprocess.Popen([sys.executable, '-u', *args], cwd=BASE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace', creationflags=0x08000000 if os.name == 'nt' else 0)
        except OSError as exc:
            messagebox.showerror('启动失败', str(exc))
            if self.mode == 'download':
                for item in self.event_items.values():
                    self.table.set(item, 'status', '失败')
                self.failed = self.retry_plan()
            self.set_busy(False)
            return
        self.set_busy(True)
        self.status.set('正在登录…' if self.mode == 'login' else f'正在处理 {len(self.links)} 个链接…')
        process, session_dir = self.process, self.session_dir
        def read_output():
            try:
                with (session_dir / 'run.log').open('w', encoding='utf-8') as logfile:
                    for line in process.stdout:
                        logfile.write(line)
                        logfile.flush()
                        self.messages.put(('line', line))
            finally:
                process.stdout.close()
                self.messages.put(('exit', process.wait()))
        threading.Thread(target=read_output, daemon=True).start()
        return True

    def login(self, platform, force=False):
        if self.process:
            return
        try:
            self.prepare_session()
        except OSError as exc:
            messagebox.showerror('启动失败', str(exc))
            return
        self.mode = 'login'
        self.login_platform = platform
        self.login_verified = False
        self.account_generation[platform] += 1
        self.account_checks.discard(platform)
        self.launch(['accounts.py', platform, *(['--force'] if force else [])])

    def retry_plan(self, rows=None):
        # If a homepage is being rescanned it covers its selected children too.
        targets = {}
        for row in self.table.get_children() if rows is None else rows:
            if self.table.set(row, 'status') not in RETRYABLE:
                continue
            url = self.table.set(row, 'url')
            retries = self.author_retry_urls.get(row) or [self.row_retry_urls.get(row, url)]
            targets.setdefault(self.row_parent.get(row, row), []).extend(retries)
        links = []
        for owner, urls in targets.items():
            original = self.table.set(owner, 'url')
            links.extend([original] if original in urls else urls)
        return list(dict.fromkeys(links))

    def retry(self):
        self.start(self.retry_plan(), preserve=True)

    def update_retry_selection(self, event=None, busy=None):
        busy = bool(self.process) if busy is None else busy
        eligible = any(self.table.set(item, 'status') in RETRYABLE for item in self.table.selection())
        self.retry_selected_button.configure(state='normal' if eligible and not busy else 'disabled')
        if eligible and not busy:
            self.retry_selected_button.pack(side='right')
        else:
            self.retry_selected_button.pack_forget()
        state = 'normal' if self.table.selection() else 'disabled'
        self.copy_button.configure(state=state)
        self.detail_button.configure(state=state)

    def selected_row(self):
        selected = self.table.selection()
        focus = self.table.focus()
        return focus if focus in selected else selected[0] if selected else None

    def copy_selected_link(self, event=None):
        self.copy_links(self.table.set(row, 'url') for row in self.table.selection())
        return 'break'

    def copy_links(self, links):
        links = list(dict.fromkeys(links))
        if not links:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append('\n'.join(links))
            warning = self.copy_warning(links)
            self.transfer.set(f'已复制 {len(links)} 条链接' + (' · ' + warning if warning else ''))
        except tk.TclError:
            messagebox.showerror('复制失败', '无法写入剪贴板，请稍后重试。')

    def refresh_copy_failures(self):
        self.copy_failures_button.configure(state='normal' if self.failed_works else 'disabled')
        if self.failed_works:
            self.copy_failures_button.pack(side='right')
        else:
            self.copy_failures_button.pack_forget()

    def copy_warning(self, links):
        unknown = {url for row, url in self.failed_works.items() if self.row_retry_urls.get(row, url) != url}
        count = len(unknown.intersection(links))
        return f'{count} 条作品日期未明，直接下载不受日期筛选限制，建议重试主页' if count else ''

    def failed_links(self, parent=None):
        return list(dict.fromkeys(url for row, url in self.failed_works.items()
                                  if parent is None or self.row_parent.get(row) == parent))

    def copy_failed_links(self, parent=None):
        links = self.failed_links(parent)
        if links:
            self.copy_links(links)
        else:
            messagebox.showinfo('没有失败作品链接', '当前没有已取得链接且处理失败的作品。')

    def show_row_menu(self, event):
        row = self.table.identify_row(event.y)
        if row:
            self.table.selection_set(row); self.table.focus(row)
            try:
                self.row_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.row_menu.grab_release()

    def show_selected_detail(self, event=None):
        if event is not None and self.table.identify_column(event.x) == '#2':
            row = self.table.identify_row(event.y)
            if row:
                self.table.selection_set(row); self.table.focus(row)
                self.select_link_text(row)
            return
        row = self.selected_row()
        if not row:
            return
        window = tk.Toplevel(self.root)
        window.title('链接详情')
        window.transient(self.root)
        body = ttk.Frame(window,padding=self.px(22))
        body.pack(fill='both',expand=True)
        heading = ttk.Frame(body)
        heading.pack(fill='x',pady=(0,self.px(14)))
        ttk.Label(heading,text='链接详情',font=(FONT,15,'bold')).pack(side='left')
        ttk.Label(heading,text=self.table.set(row,'status'),style='Muted.TLabel').pack(side='right')
        link = self.table.set(row, 'url')
        text = scrolledtext.ScrolledText(body,width=72,height=12,wrap='word',font=(FONT,10),
                                         relief='flat',bd=0,highlightthickness=0,bg='#f5f7fb',fg=INK,
                                         padx=self.px(13),pady=self.px(12))
        text.pack(fill='both', expand=True)
        content = link + '\n'
        content += '\n' + self.table.set(row, 'detail')
        stats = self.row_stats.get(row)
        if stats and stats.get('missing'):
            content += (f"\n\n已获取 {stats['listed']} / {stats['total']} 条作品链接。"
                        f"差额 {stats['missing']} 条没有可复制的链接，也无法判断是否在日期范围内。"
                        "\n可重试主页，已完整保存的作品会自动跳过。")
        failed = self.failed_links(row)
        if failed:
            content += f'\n\n失败作品链接（{len(failed)} 条）\n' + '\n'.join(failed)
        warning = self.copy_warning(failed or [link])
        if warning:
            content += '\n\n' + warning
        error = self.row_errors.get(row)
        if error and not (stats and stats.get('missing') and error.startswith('主页未取全')):
            content += '\n\n详细错误：\n' + error
        text.insert('1.0', content); text.configure(state='disabled')
        buttons = ttk.Frame(body)
        buttons.pack(anchor='e',pady=(self.px(14),0))
        ttk.Button(buttons, text='复制主页链接' if stats else '复制链接',
                   command=lambda: self.copy_links([link])).pack(side='left')
        if stats:
            ttk.Button(buttons, text=f'复制失败作品链接（{len(failed)}）',
                       state='normal' if failed else 'disabled',
                       command=lambda: self.copy_failed_links(row)).pack(side='left', padx=self.px(6))
        center_dialog(window,self.root)

    def select_link_text(self, row):
        if self.link_entry is not None:
            self.link_entry.destroy()
        box = self.table.bbox(row, 'url')
        if not box:
            return
        self.link_entry = entry = ttk.Entry(self.table, foreground=BLUE)
        entry.insert(0, self.table.set(row, 'url'))
        entry.configure(state='readonly')
        entry.place(x=box[0], y=box[1], width=box[2], height=box[3])
        entry.focus_set(); entry.selection_range(0, 'end')
        def dismiss(event=None):
            if self.link_entry is entry:
                self.link_entry = None
            entry.destroy()
        entry.bind('<FocusOut>', dismiss)
        entry.bind('<Escape>', dismiss)
        entry.bind('<MouseWheel>', dismiss)

    def retry_selected(self):
        links = self.retry_plan(self.table.selection())
        if links:
            self.start(links, preserve=True)

    def render_row_detail(self, row):
        stats, error = self.row_stats.get(row), self.row_errors.get(row, '')
        text = author_summary(stats) if stats else ''
        if error:
            if stats and stats.get('missing') and error.startswith('主页未取全'):
                reason = '未取得的链接无法复制'
            elif stats and stats['failed'] and self.table.set(row, 'status') == '部分失败':
                reason = '请查看失败作品详情'
            else:
                reason = failure_reason(error)
            text += ('；' if text else '') + reason
        self.table.set(row, 'detail', text.replace('\n', ' '))

    def record_author_retry(self, row, result):
        url, stats = result['url'], result['author']
        retries = result.get('retry_urls')
        if not retries:
            # Earlier workers reported only individual post failures.
            failed = self.parent_failed_urls.get(row, set())
            retries = [link for child, link in self.failed_works.items()
                       if self.row_parent.get(child) == row and link in failed
                       and self.row_retry_urls.get(child) == link]
            if (not (stats.get('complete') or stats.get('limited'))
                    or len(retries) != stats['failed']):
                retries = [url]
        if result['status'] == 'partial' or stats.get('missing') or stats.get('incomplete'):
            retries = [url]
        self.author_retry_urls[row] = dict.fromkeys(retries or [url])

    def resolve_child_failure(self, row, result):
        url, parent = self.table.set(row, 'url'), self.row_parent.get(row)
        failed = self.parent_failed_urls.get(parent, set())
        stats = self.row_stats.get(parent)
        if url not in failed or not stats:
            return
        failed.remove(url)
        if parent in self.author_retry_urls:
            self.author_retry_urls[parent].pop(url, None)
        stats['failed'] = max(0, stats['failed'] - 1)
        stats['success'] += 1
        stats['skipped' if result == 'skipped' else 'downloaded'] += 1
        if self.table.set(parent, 'status') == '部分失败':
            if not stats['failed']:
                self.table.set(parent, 'status', '已完成'); self.table.item(parent, tags=('done',))
                self.row_errors.pop(parent, None)
                self.author_retry_urls.pop(parent, None)
            else:
                self.row_errors[parent] = f"仍有 {stats['failed']} 个作品失败"
        self.render_row_detail(parent)

    def toggle_pause(self):
        if not self.process or self.mode != 'download' or self.stop_file.exists():
            return
        marker = self.stop_file.with_name('pause')
        try:
            if self.paused:
                marker.unlink(missing_ok=True)
            else:
                marker.touch()
        except OSError as exc:
            messagebox.showerror('切换暂停失败', str(exc))
            return
        self.paused = not self.paused
        self.meter.pause(self.paused)
        self.pause_button.configure(text='继续' if self.paused else '暂停')
        self.transfer.set('已请求暂停 · 在当前网络读写或合并结束后等待' if self.paused else '继续下载中…')

    def stop(self):
        if self.process and self.stop_file:
            self.stop_file.touch()
            self.pause_button.configure(state='disabled')
            self.status.set('正在停止，等待当前网络请求或合并操作结束…')
            self.stop_button.configure(state='disabled')

    def poll(self):
        # Preserve event order and the full run.log. Batch only Tk redraws.
        log_lines = []
        pending_row = status_text = transfer_text = None
        completed = 0
        failures_changed = False
        deadline = time.monotonic() + 0.012
        for n in range(1000):
            if n and time.monotonic() >= deadline:
                break
            try:
                kind, data = self.messages.get_nowait()
            except queue.Empty:
                break
            if kind == 'pending':
                self.queue_button.configure(text=f'恢复队列 ({data})' if data else '恢复队列')
                continue
            if kind == 'account':
                if data.get('_generation') != self.account_generation[data['platform']]:
                    continue
                self.show_account(data)
                continue
            if kind == 'exit':
                pending_row = status_text = transfer_text = None
                self.process = None
                if self.mode == 'download':
                    for item in self.table.get_children():
                        if self.table.set(item, 'status') in ('下载中', '等待'):
                            self.table.set(item, 'status', '已停止' if data == 130 else '未完成')
                            self.row_errors[item] = '用户停止了任务，已完成的文件已保留' if data == 130 else '任务意外结束，请查看运行日志后重试'
                            self.render_row_detail(item)
                    self.failed = self.retry_plan()
                self.set_busy(False)
                self.status.set('本次操作完成' if data == 0 else '已停止' if data == 130 else '校验未完成，请查看日志' if self.mode == 'login' and data == 2 else '部分任务失败，请查看失败原因')
                if self.mode == 'download':
                    authors = [self.row_stats[row] for row in self.event_items.values() if row in self.row_stats]
                    if authors:
                        counts = {key: sum(s[key] for s in authors) for key in ('total', 'listed', 'processed', 'success', 'downloaded', 'skipped', 'failed', 'excluded')}
                        for key in ('missing', 'recovered', 'known'):
                            counts[key] = sum(s.get(key, 0) for s in authors)
                        counts.update(total_known=all(s.get('total_known') for s in authors), limited=any(s.get('limited') for s in authors))
                        self.status.set(('已停止 · ' if data == 130 else '主页统计 · ') + author_summary(counts))
                self.transfer.set(TRANSFER_MODE + ' · 日志已保存')
                if self.mode == 'login' and not self.closing and not self.login_verified:
                    self.refresh_accounts(self.login_platform)
                if self.closing:
                    if log_lines:
                        self.append_log(''.join(log_lines))
                    self.root.destroy()
                    return
            elif data.startswith('@@LOGIN '):
                try:
                    result = json.loads(data[8:])
                    self.show_account(result)
                    self.login_verified = result['state'] == 'logged_in'
                except (ValueError, KeyError):
                    log_lines.append(data)
            elif data.startswith('@@EVENT '):
                try:
                    result = json.loads(data[8:])
                    if result['status'] == 'rechecking':
                        status_text = (f"正在复核第 {result['page']} 页 · 已取得 {result['listed']}/{result['total']} 条链接"
                                       f" · 新找到 {result['recovered']} 条")
                    if result['status'] == 'post_failed':
                        row = self.url_rows.get(result['url'])
                        if row is None:
                            row = self.table.insert('', 'end', values=(PLATFORMS[result['platform']], result['url'], '失败', ''), tags=('failed',))
                            self.url_rows[result['url']] = row
                        else:
                            self.table.set(row, 'status', '失败')
                            self.table.item(row, tags=('failed',))
                        self.row_errors[row] = result.get('error', '')
                        self.failed_works[row] = result['url']
                        failures_changed = True
                        if self.running_item is not None:
                            self.row_parent[row] = self.running_item
                            self.parent_failed_urls.setdefault(self.running_item, set()).add(result['url'])
                        retry_url = result['url'] if result.get('retryable', True) else self.table.set(self.running_item, 'url')
                        self.row_retry_urls[row] = retry_url
                        self.render_row_detail(row)
                        log_lines.append('[作品失败] ' + result['url'] + ': ' + result.get('error', '') + '\n')
                    if result['status'] == 'post_result':
                        row = self.url_rows.get(result['url'])
                        if row is not None and row != self.running_item:
                            self.table.set(row, 'status', '日期范围外' if result['result'] == 'filtered' else STATUS[result['result']])
                            self.table.item(row, tags=(result['result'],))
                            self.row_errors.pop(row, None); self.row_retry_urls.pop(row, None)
                            self.failed_works.pop(row, None)
                            failures_changed = True
                            self.parent_failed_urls.get(self.running_item, set()).discard(result['url'])
                            self.render_row_detail(row)
                    if result['status'] == 'author_progress':
                        status_text = '主页正在下载 · ' + author_summary(result)
                        self.meter.author(result)
                        if self.running_item is not None:
                            self.row_stats[self.running_item] = result
                            pending_row = self.running_item
                    if 'index' in result:
                        item = self.event_items.get(str(result['index']), str(result['index']))
                        stats = result.get('author')
                        if stats:
                            self.row_stats[item] = stats
                        label = '部分失败' if stats and result['status'] == 'failed' and stats['failed'] else STATUS.get(result['status'], result['status'])
                        self.table.set(item, 'status', label)
                        self.table.item(item, tags=(result['status'],))
                        if result['status'] == 'running':
                            self.running_item = item
                            self.meter.next_link(result['index'], len(self.links))
                        if result.get('error'):
                            self.row_errors[item] = result['error']
                        if stats and result['status'] in ('failed', 'partial'):
                            self.record_author_retry(item, result)
                        if result['status'] == 'failed' and result.get('post_url'):
                            self.failed_works[item] = result['post_url']
                            failures_changed = True
                        if result['status'] in ('done', 'skipped', 'filtered'):
                            self.failed_works.pop(item, None)
                            failures_changed = True
                            self.row_errors.pop(item, None)
                            if not stats:
                                self.resolve_child_failure(item, result['status'])
                            self.row_retry_urls.pop(item, None)
                        self.render_row_detail(item)
                        if result['status'] in ('done', 'skipped', 'failed', 'partial', 'filtered'):
                            pending_row = status_text = None
                            completed += 1
                except (ValueError, KeyError, tk.TclError):
                    log_lines.append(data)
            elif data.startswith('@@MEDIA '):
                try:
                    media = json.loads(data[8:])
                    transfer_text = self.meter.update(media)
                except (ValueError, KeyError, ZeroDivisionError):
                    log_lines.append(data)
            else:
                log_lines.append(data)
        if log_lines:
            self.append_log(''.join(log_lines))
        if pending_row is not None:
            self.render_row_detail(pending_row)
        if status_text:
            self.status.set(status_text)
        if transfer_text and not self.paused:
            self.transfer.set(transfer_text)
        if failures_changed:
            self.refresh_copy_failures()
        if completed:
            count = int(float(self.progress['value'])) + completed
            self.progress.configure(value=count)
            self.summary.set(f"{len(self.links)} 个链接 · 已处理 {count}")
        self.poll_job = self.root.after(100 if self.messages.empty() else 1, self.poll)

    def close(self):
        if self.process:
            self.closing = True
            self.stop()
        else:
            self.root.destroy()


def main():
    enable_high_dpi()
    root = tk.Tk()
    try:
        App(root).root.mainloop()
    except Exception:
        import traceback
        state = BASE / 'state'; state.mkdir(exist_ok=True)
        path = state / 'startup-error.log'
        path.write_text(traceback.format_exc(), encoding='utf-8')
        messagebox.showerror('启动失败', f'请查看错误日志：{path}')
        raise


if __name__ == '__main__':
    main()
