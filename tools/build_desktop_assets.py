"""Build the Tk control sprite sheets. Pillow is only needed by this developer script."""
from pathlib import Path
from PIL import Image, ImageDraw

OUTPUT = Path(__file__).resolve().parents[1] / 'ui_assets'
OUTPUT.mkdir(exist_ok=True)
BLUE, DARK, WHITE = '#365ee9', '#52647f', '#ffffff'


def build(scale):
    atlas = Image.new('RGBA', (round(660 * scale), round(430 * scale)))
    sprites = {}
    x = y = row = 0
    def start(width=24, height=24):
        nonlocal sprite, draw
        sprite = Image.new('RGBA', (width * 8, height * 8))
        draw = ImageDraw.Draw(sprite)
    def end(name, w=18, h=None):
        nonlocal x,y,row
        w,h = round(w*scale), round((h or w)*scale)
        if x+w > atlas.width:
            x=0
            y+=row
            row=0
        assert y+h <= atlas.height
        atlas.paste(sprite.resize((w,h),Image.Resampling.LANCZOS),(x,y))
        sprites[name] = (x,y,w,h)
        x+=w
        row=max(row,h)
    def coords(values):
        return tuple(round(v*8) for v in values)
    def line(*points, color=DARK, width=1.85):
        draw.line(coords(points), color, width=round(8*width), joint='curve')
        for a,b in zip(points[::2],points[1::2]):
            dot(a,b,width/2,color)
    def dot(a,b,r,c):
        draw.ellipse(coords([a-r,b-r,a+r,b+r]),fill=c)
    def rect(x1,y1,x2,y2,r,fill,stroke=None,width=1.8):
        draw.rounded_rectangle(coords((x1,y1,x2,y2)),round(r*8),fill=fill,outline=stroke,width=round(width*8))
    def arc(x1,y1,x2,y2,a,b,col=DARK,weight=2):
        draw.arc(coords((x1,y1,x2,y2)),a,b,col,width=round(weight*8))
    def tray(color):
        line(12,3,12,14, color=color,width=2.1)
        line(7,10,12,15,17,10,color=color,width=2.1)
        line(3,15,3,19,4,20,20,20,21,19,21,15,color=color,width=2.1)

    sprite = draw = None
    start()
    rect(0,0,24,24,6,BLUE)
    line(12,4.8,12,13.6,color=WHITE,width=1.9)
    line(8.2,10.5,12,14.3,15.8,10.5,color=WHITE,width=1.9)
    line(5.5,15,5.5,17,7,18.5,17,18.5,18.5,17,18.5,15,color='#cde3ff',width=1.75)
    end('logo',35)
    start();tray(WHITE);end('download',19)
    start()
    rect(4,5,20,22,2.6,None,BLUE)
    rect(8,2,16,8,2,WHITE,BLUE)
    line(9,12,15,12,color=BLUE)
    line(9,16,13,16,color=BLUE)
    end('paste',16)
    start()
    line(3,11,3,5,9,5,11,7,20,7,20,11)
    line(2,10,22,10,20,20,4,20,2,10)
    end('folder')
    start()
    arc(2,2,22,22,-149,182)
    line(2.7,4.5,2.7,10,8,10)
    line(12,7,12,12,16,14)
    end('history',19)
    start()
    rect(3,3,21,21,4,None,DARK)
    dot(12,9,2.8,DARK)
    arc(6,13,18,23,180,360)
    end('accounts',19)
    start()
    draw.ellipse(coords((3,2,13,12)),outline=DARK,width=15)
    arc(0.8,13,15.2,27,180,360)
    line(15,12,22,12)
    line(18.5,8.5,18.5,15.5)
    end('authors',19)
    start()
    line(3,5,20,5);line(3,11,12,11);line(3,17,10,17)
    line(16,11,16,20,22,15.5,16,11)
    end('queue',19)
    start()
    rect(2,3,22,22,3,None,DARK)
    line(7,1,7,6);line(17,1,17,6);line(3,9,21,9)
    dot(8,14,1.3,DARK);dot(13,14,1.3,DARK)
    end('calendar',16)
    start()
    line(4,4,4,20,11,20)
    line(4,4,14,4,19,9,19,12)
    line(13,4,13,10,19,10)
    line(13,17,21,17);line(17,13,17,21)
    end('file',16)
    start()
    line(4,5,20,5,color=BLUE);line(4,12,20,12,color=BLUE);line(4,19,20,19,color=BLUE)
    for i,j in [(9,5),(15,12),(9,19)]:
        dot(i,j,3,BLUE);dot(i,j,1.4,WHITE)
    end('settings',19)
    start()
    for j in (5,12,19):
        dot(4,j,1.45,BLUE);line(9,j,21,j,color=BLUE)
    end('list',19)
    start()
    arc(1,9,15,23,-49,318,BLUE)
    arc(9,1,23,15,131,498,BLUE)
    line(8,16,16,8,color=BLUE)
    end('link',19)
    start()
    line(6,9,12,15,18,9)
    end('down',16)
    for name,color in [('check',BLUE),('off',WHITE),('inactive','#eef1f7')]:
        start();rect(1,1,23,23,6,color,BLUE if name=='check' else '#bac6db')
        if name=='check':
            line(6.5,12.3,10.4,16.2,17.6,8.4,color=WHITE,width=2.5)
        end(name,16)
    for name,fill,stroke,r in [
        ('panel',WHITE,'#dfe5f0',14),('normal','#f0f3f9',None,7),
        ('hover','#e5ebfa',None,7),('disabled','#f6f8fb',None,7),
        ('primary',BLUE,None,8),('pressed','#2348cc',None,8),('light','#eaf0ff',None,7),
        ('field','#f8faff','#d9e1ee',9),('focus','#f9fbff','#7394ff',9),
        ('border',WHITE,'#d5deec',6),('active',WHITE,BLUE,6),('flat',WHITE,None,7),
        ('danger','#fff1ef',None,7)]:
        w,h = {'panel':(300,156),'field':(280,92),'focus':(280,92)}.get(name,(94,26))
        start(w,h)
        draw.rectangle((0,0,w*8,h*8),fill='#f3f5fa' if name=='panel' else WHITE)
        rect(0,0,w-.125,h-.125,r,fill,stroke,1)
        end(name,w,h)
    for name,color in [('track','#e9eef6'),('fill',BLUE)]:
        start(140,5)
        draw.rectangle((0,0,140*8,5*8),fill=WHITE)
        rect(0,0,139.875,4.875,2.5,color)
        end(name,140,5)
    start(110,76)
    dot(55,39,35,'#f1f5ff')
    dot(9,42,2.5,'#aac0ff')
    dot(92,17,2,'#9dbaff')
    line(16,14,16,22,color='#c1d3ff',width=2.2);line(12,18,20,18,color='#c1d3ff',width=2.2)
    line(95,47,95,57,color='#a4bfff',width=2);line(90,52,100,52,color='#a4bfff',width=2)
    draw.polygon(coords((23,46,35,27,75,27,87,46,87,62,23,62)),fill='#acc6ff')
    rect(36,10,74,53,5,WHITE,'#89aafa',2)
    line(55,19,55,35,color=BLUE,width=3.2)
    line(48,29,55,36,62,29,color=BLUE,width=3.2)
    rect(23,44,87,65,5,'#7299fc')
    rect(44,41,66,51,4,'#c4d8ff')
    end('empty',100,70)
    atlas.save(OUTPUT/f'desktop-{round(scale*100)}.png',optimize=True)
    return sprites


if __name__ == '__main__':
    import json
    index = {str(n): build(n/100) for n in (100,125,150,175,200,250)}
    (OUTPUT/'icons.json').write_text(json.dumps(index,separators=(',',':')),encoding='utf-8')
