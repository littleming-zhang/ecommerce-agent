"""合成真实浏览器双视角截图；标题明确标注离线模型，不改动应用截图内容。"""
import json
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

root = Path('docs/media/frames')
metadata = json.loads((root/'manifest.json').read_text())
font = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 23)
small = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 17)
frames = []
for index, entry in enumerate(metadata):
    canvas = Image.new('RGB', (1600, 690), '#0f172a')
    draw = ImageDraw.Draw(canvas)
    draw.text((25, 11), entry['title'], font=font, fill='white')
    draw.text((25, 46), '买家客服', font=small, fill='#93c5fd')
    draw.text((825, 46), '商家工作台', font=small, fill='#99f6e4')
    draw.text((1050, 18), '离线脚本模型 · 真实业务流程回放', font=small, fill='#cbd5e1')
    for side, x in (('buyer', 0), ('merchant', 800)):
        screenshot = Image.open(root/f'{index}-{side}.png').convert('RGB').resize((800, 604), Image.Resampling.LANCZOS)
        canvas.paste(screenshot, (x, 78))
    frames.append(canvas.quantize(colors=128))
frames[0].save('docs/media/commerce-demo.gif', save_all=True, append_images=frames[1:],
               duration=[e['duration_ms'] for e in metadata], loop=0, optimize=True)
print('Saved commerce-demo.gif:', sum(e['duration_ms'] for e in metadata)/1000, 'seconds')
