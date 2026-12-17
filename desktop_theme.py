"""Shared desktop styles and placement for Tk windows."""
import json
from pathlib import Path
import tkinter as tk
from tkinter import ttk

BG, INK, MUTED, BLUE = '#f3f5fa', '#192643', '#64738c', '#365ee9'
LINE = '#dfe5f0'
FONT = 'Microsoft YaHei UI'


def center_dialog(window, parent):
    window.update_idletasks()
    w = max(window.winfo_width(), window.winfo_reqwidth() if window.winfo_width() <= 1 else 0)
    h = max(window.winfo_height(), window.winfo_reqheight() if window.winfo_height() <= 1 else 0)
    x = parent.winfo_rootx() + (parent.winfo_width() - w) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - h) // 2
    window.geometry(f'+{max(0, x)}+{max(0, y)}')
    window.bind('<Escape>', lambda _: window.destroy())


def install(root, scale):
    px = lambda value: round(scale * value)
    assets = Path(__file__).with_name('ui_assets')
    sheets = json.loads((assets / 'icons.json').read_text(encoding='utf-8'))
    key = min(sheets, key=lambda candidate: abs(int(candidate) - scale * 100))
    sheet = tk.PhotoImage(master=root, file=assets / f'desktop-{key}.png')
    icons = root.desktop_images = {}
    for name, (x, y, w, h) in sheets[key].items():
        part = tk.PhotoImage(master=root, width=w, height=h)
        root.tk.call(part, 'copy', sheet, '-from', x, y, x+w, y+h)
        icons[name] = part
    root.iconphoto(True, icons['logo'])
    style = ttk.Style(root)
    style.theme_use('clam')
    text = (FONT, 10)
    small = (FONT, 9)
    style.configure('.', font=text, background='white', foreground=INK)
    style.configure('TFrame', background='white')
    style.configure('TLabel', foreground=INK, background='white')
    style.configure('Muted.TLabel', foreground=MUTED, font=small)
    style.configure('Title.TLabel', font=(FONT, 12, 'bold'))
    style.configure('TSeparator', background=LINE)
    style.configure('TButton', width=-1, anchor='center', font=text, foreground='#354865',
                    padding=(px(12), px(7)), borderwidth=0)

    def element(name, base, *states):
        style.element_create(name, 'image', icons[base],
                             *((state, icons[tile]) for state,tile in states),
                             border=round(int(key) * (15 if base=='panel' else 10) / 100),
                             width=px(21),height=px(21),
                             padding=0, sticky='nsew')

    for prefix, base, hover, disabled, color in [
            ('','normal','hover','disabled','#354865'),
            ('Primary.','primary','pressed','disabled','white'),
            ('Link.','flat','light','flat',BLUE),
            ('Quiet.','flat','normal','flat',MUTED),
            ('Nav.','flat','normal','flat','#354865'),
            ('Tint.','light','hover','disabled',BLUE),
            ('Stop.','danger','danger','disabled','#b24242')]:
        target = prefix + 'TButton'
        name = 'Surface.' + target
        element(name,base,('disabled',disabled),('pressed',hover),('active',hover),('focus',hover))
        style.layout(target, [(name, {'sticky':'nsew','children':[
            ('Button.padding', {'sticky':'nsew','children':[
                ('Button.label', {'sticky':'nsew'})]})]})])
        style.configure(target, foreground=color, focusthickness=0)
        style.map(target, background=[('disabled','white'),('active','white'),('!disabled','white')],
                  foreground=[('disabled','#96a3b8')])
    style.configure('Primary.TButton', font=(FONT,10,'bold'),padding=(px(18),px(9)))
    for target in ('Quiet.TButton', 'Link.TButton', 'Tint.TButton'):
        style.configure(target, font=small,padding=(px(9),px(6)))
    for name, base in [('Panel','panel'),('Input','field'),('Focused','focus')]:
        element(name, base)
        style.layout(name+'.TFrame',[(name,{'sticky':'nsew'})])
    style.configure('Panel.TFrame',background=BG)
    style.element_create('Tick', 'image', icons['off'], ('selected',icons['check']),
                         ('disabled',icons['inactive']),sticky='w')
    style.layout('TCheckbutton',[('Checkbutton.padding',{'sticky':'nsew','children':[
        ('Tick',{'side':'left'}),('Checkbutton.focus',{'side':'left','children':[
            ('Checkbutton.label',{'sticky':'w'})]})]})])
    style.configure('TCheckbutton', padding=(0,px(3)), background='white', foreground='#354865',
                    focuscolor=BLUE)
    style.map('TCheckbutton', background=[('active','white')], foreground=[('active',BLUE)])
    element('Field', 'border', ('disabled','disabled'),('focus','active'))
    for kind in ('Entry','Combobox','Spinbox'):
        target = 'T'+kind
        controls = []
        if kind=='Spinbox':
            controls = [('Spinbox.arrows',{'side':'right','sticky':'ns','children':[
                ('Spinbox.uparrow',{'side':'top','sticky':'ew'}),
                ('Spinbox.downarrow',{'side':'bottom','sticky':'ew'})]})]
        # Retain the native field and arrow names used by Tk's mouse bindings.
        if kind=='Combobox':
            style.element_create('Picker.downarrow','image',icons['down'])
            controls = [('Picker.downarrow',{'side':'right','sticky':'ns'})]
        style.layout(target,[('Field',{'sticky':'nsew','children':[
            (kind+'.padding',{'sticky':'nsew','children':controls+[
                (kind+'.textarea',{'sticky':'nsew'})]})]})])
        style.configure(target, padding=(px(9),px(7)), arrowsize=px(13),
                        arrowcolor=MUTED, borderwidth=0, insertcolor=BLUE,
                        fieldbackground='white', foreground=INK, background='white')
        style.map(target, fieldbackground=[('readonly','white')], background=[('readonly','white')],
                  foreground=[('disabled','#96a3b8')])
    style.configure('Treeview', rowheight=px(38), background='white', fieldbackground='white',
                    foreground='#344865', borderwidth=0, relief='flat', font=text)
    style.layout('Treeview',[('Treeview.treearea',{'sticky':'nsew'})])
    style.configure('Treeview.Heading', background='#f5f7fb', foreground='#536682',
                    borderwidth=0, relief='flat', font=(FONT,9,'bold'),padding=(px(7),px(9)))
    style.map('Treeview', background=[('selected','#e9efff')],foreground=[('selected','#204ab9')])
    for part, sprite in [('trough','track'),('pbar','fill')]:
        style.element_create('Load.'+part,'image',icons[sprite],border=px(2),padding=0,width=px(5),sticky='nsew')
    style.layout('Horizontal.TProgressbar',[('Load.trough',{'sticky':'ew','children':[
        ('Load.pbar',{'side':'left','sticky':'ns'})]})])
    style.layout('Vertical.TScrollbar',[('Vertical.Scrollbar.trough',{'sticky':'ns','children':[
        ('Vertical.Scrollbar.thumb',{'expand':True, 'sticky':'nswe'})]})])
    style.configure('Vertical.TScrollbar', background='#d8dfeb', troughcolor='#f7f9fc',
                    width=px(9),borderwidth=0,arrowsize=px(9),gripcount=0)
    root.option_add('*TCombobox*Listbox.font',text)
    return icons
