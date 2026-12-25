from PIL import Image, ImageDraw, ImageFilter
from pathlib import Path
import math
base=Path(".proof-assets"); base.mkdir(exist_ok=True)
width,height=540,960
im=Image.new("RGB",(width,height))
px=im.load()
for y in range(height):
  for x in range(width):
    v=max(0,1-math.hypot((x-width*.42)/width,(y-height*.3)/height))
    px[x,y]=(int(224+18*v-10*y/height),int(213+15*v-11*y/height),int(205+12*v-9*y/height))
d=ImageDraw.Draw(im)
# Original geometric, stylized portrait, not a real person.
d.rounded_rectangle((124,414,418,1040),radius=106,fill=(43,49,66),outline=(33,36,46),width=5)
d.rounded_rectangle((226,340,314,478),radius=32,fill=(174,123,98))
d.ellipse((174,162,364,403),fill=(201,151,118),outline=(135,90,76),width=3)
d.rounded_rectangle((169,153,370,242),radius=48,fill=(48,39,43))
d.ellipse((213,255,224,267),fill=(36,30,35));d.ellipse((312,255,323,267),fill=(36,30,35))
d.arc((238,284,301,330),0,180,fill=(111,65,64),width=3)
im.save(base/"portrait.png")
mask=Image.new("RGBA",(width,height),(255,255,255,255)); m=ImageDraw.Draw(mask)
m.rounded_rectangle((124,414,418,1040),radius=106,fill=(255,255,255,0))
m.rounded_rectangle((226,340,314,478),radius=32,fill=(255,255,255,0))
m.ellipse((174,162,364,403),fill=(255,255,255,0))
m.rounded_rectangle((169,153,370,242),radius=48,fill=(255,255,255,0))
p=base/"masks";p.mkdir(exist_ok=True)
for i in range(48): mask.save(p/f"{i:05d}.png")
Path(".proof-output").mkdir(exist_ok=True)
