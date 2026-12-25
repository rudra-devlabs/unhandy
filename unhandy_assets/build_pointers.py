"""Rebuild the matte Windows and WebView pointers with Pillow (development only).

Keep the legacy chrome filenames for existing cursor schemes and shortcuts.
"""
from math import cos, pi, sin
from pathlib import Path
from struct import pack

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
INK = '#1b1b1b'
PAPER = '#ffffff'


def render(size, kind='arrow', phase=0):
    scale = max(2, 512 // size)
    unit = size * scale / 32
    img = Image.new('RGBA', (size * scale,) * 2)
    draw = ImageDraw.Draw(img)

    def xy(x, y):
        return round(x * unit), round(y * unit)

    def dot(x, y, r, color):
        draw.ellipse([xy(x-r, y-r), xy(x+r, y+r)], fill=color)

    if kind == 'text':
        for color, width in [(PAPER, 4), (INK, 1.8)]:
            for a, b in [((16, 5), (16, 27)), ((12, 5), (20, 5)), ((12, 27), (20, 27))]:
                draw.line([xy(*a), xy(*b)], color, round(unit * width))
                for p in (a, b):
                    dot(*p, width / 2, color)
    else:
        # The apex stays fixed at the click hotspot throughout the animation.
        span = max(0.1, abs(cos(phase))) if kind == 'spin' else 1
        edge = [(16, 2.5), (28, 28)]
        for i in range(1, 49):
            t = i / 48
            edge.append((28 - 24*t, 28 - 30*t*(1-t)))
        points = [xy(16 + (x-16)*span, y) for x, y in edge]
        for color, width in [(PAPER, 4.6), (INK, 2)]:
            draw.polygon(points, color)
            draw.line(points + points[:1], color, round(unit*width), joint='curve')
            for x, y in (edge[0], edge[1], edge[-1]):
                dot(16 + (x-16)*span, y, width/2, color)
        if kind in ('thinking', 'verifying'):
            dot(26, 8, 6, PAPER)
            dot(26, 8, 5, INK)
            if kind == 'thinking':
                for i in range(3):
                    angle = phase + i*2*pi/3
                    dot(26 + 2.7*cos(angle), 8 + 2.7*sin(angle), 1.15-i*.2, PAPER)
            else:
                y = 8 + 2*sin(phase)
                draw.line([xy(23, y), xy(29, y)], PAPER, round(1.4*unit))
    return img.resize((size, size), Image.Resampling.LANCZOS)


def cursor(kind, phase=0, sizes=(32, 40, 48, 64, 96, 128)):
    directory = pack('<HHH', 0, 2, len(sizes))
    data = bytearray()
    for size in sizes:
        img = render(size, kind, phase).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        pixels = img.tobytes('raw', 'BGRA')
        # Windows requires DWORD-aligned, 1-bit transparency mask scanlines.
        stride = ((size+31)//32)*4
        mask = bytearray(stride*size)
        for i, alpha in enumerate(pixels[3::4]):
            if not alpha:
                y, x = divmod(i, size)
                mask[y*stride+x//8] |= 128 >> (x%8)
        dib = pack('<IiiHHIIiiII', 40, size, 2*size, 1, 32, 0, len(pixels), 0, 0, 0, 0)
        record = dib + pixels + mask
        hotspot = size//2 if kind == 'text' else round(size*2/32)
        directory += pack('<BBBBHHII', size, size, 0, 0, size//2, hotspot,
                          len(record), 6 + 16*len(sizes) + len(data))
        data.extend(record)
    return directory + data


def chunk(tag, payload):
    return tag + pack('<I', len(payload)) + payload + bytes(len(payload)%2)


def build():
    art, native = ROOT/'art', ROOT/'native'
    for name, kind, sizes in [('chrome', 'arrow', (32, 40, 48, 64, 96, 128, 512)),
                              ('text', 'text', (32, 64, 256))]:
        for size in sizes:
            render(size, kind).save(art/f'{name}-{size}.png')
        (native/f'{name}.cur').write_bytes(cursor(kind))
    for name, kind in [('shine', 'spin'), ('thinking', 'thinking'), ('verifying', 'verifying')]:
        phases = [i*2*pi/20 for i in range(20)]
        header = pack('<9I', 36, len(phases), len(phases), 0, 0, 0, 0, 3, 1)
        frames = b''.join(chunk(b'icon', cursor(kind, p, (32, 48, 64))) for p in phases)
        (native/f'{name}.ani').write_bytes(chunk(b'RIFF', b'ACON' + chunk(b'anih', header)
                                                   + chunk(b'LIST', b'fram' + frames)))
    spin = [render(256, 'spin', p) for p in phases]
    spin[0].save(art/'spin.webp', save_all=True, append_images=spin[1:], duration=50, lossless=True)


if __name__ == '__main__':
    build()
