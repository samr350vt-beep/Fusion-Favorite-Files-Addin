"""Generate the add-in's toolbar icons (pure Python, no dependencies).

Writes FavoriteFiles/resources/{star,file,folder}/{16x16,32x32}[@2x].png
Run:  python3 tools/make_icons.py
"""

import math
import os
import struct
import zlib

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'FavoriteFiles', 'resources')
SS = 4  # supersampling per axis


def png(path, w, h, rgba_rows):
    raw = b''.join(b'\x00' + bytes(row) for row in rgba_rows)

    def chunk(tag, data):
        c = struct.pack('>I', len(data)) + tag + data
        return c + struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff)

    data = (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


def inside(poly, x, y):
    n, hit = len(poly), False
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            hit = not hit
    return hit


def render(size, layers):
    """layers: list of (polygon in unit coords 0..1, (r,g,b)) painted in order."""
    rows = []
    for py in range(size):
        row = []
        for px in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(SS):
                for sx in range(SS):
                    x = (px + (sx + 0.5) / SS) / size
                    y = (py + (sy + 0.5) / SS) / size
                    color = None
                    for poly, rgb in layers:
                        if inside(poly, x, y):
                            color = rgb
                    if color:
                        acc[0] += color[0]; acc[1] += color[1]; acc[2] += color[2]; acc[3] += 1
            n = acc[3]
            if n:
                row += [round(acc[0] / n), round(acc[1] / n), round(acc[2] / n), round(255 * n / SS / SS)]
            else:
                row += [0, 0, 0, 0]
        rows.append(row)
    return rows


def star(outer=0.48, inner=0.2, cx=0.5, cy=0.53):
    pts = []
    for i in range(10):
        r = outer if i % 2 == 0 else inner
        a = -math.pi / 2 + i * math.pi / 5
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    return pts


ICONS = {
    'star': [(star(), (196, 140, 20)), (star(0.36, 0.15), (250, 196, 40))],
    'folder': [
        ([(0.06, 0.22), (0.40, 0.22), (0.48, 0.32), (0.94, 0.32), (0.94, 0.84), (0.06, 0.84)], (176, 130, 50)),
        ([(0.06, 0.40), (0.94, 0.40), (0.94, 0.84), (0.06, 0.84)], (226, 178, 84)),
    ],
    'file': [
        ([(0.18, 0.06), (0.62, 0.06), (0.84, 0.28), (0.84, 0.94), (0.18, 0.94)], (110, 120, 135)),
        ([(0.24, 0.12), (0.58, 0.12), (0.58, 0.32), (0.78, 0.32), (0.78, 0.88), (0.24, 0.88)], (236, 240, 245)),
    ],
}


def main():
    for name, layers in ICONS.items():
        for base in (16, 32):
            for scale, suffix in ((1, ''), (2, '@2x')):
                px = base * scale
                png(os.path.join(ROOT, name, f'{base}x{base}{suffix}.png'), px, px, render(px, layers))
    print('icons written to', os.path.normpath(ROOT))


if __name__ == '__main__':
    main()
