# Harness icon (source: a Codex imagegen draft on black, 2026-11-30): key the black background out of the Codex draft, crop to the drawing, square it, and write the
# sizes Windows uses (ico 16/24/32/48/64/128/256 + tray PNGs). Small sizes are sampled per cell (majority colour) so
# the pixel art stays crisp instead of being blurred by a filter.
import sys
from collections import Counter
from PIL import Image

src, outdir = sys.argv[1], sys.argv[2]  # usage: make_icon.py <draft.png> app/icon [preview.png]
im = Image.open(src).convert('RGBA')
px = im.load()
W, H = im.size
for y in range(H):
    for x in range(W):
        r, g, b, a = px[x, y]
        if max(r, g, b) < 28:
            px[x, y] = (0, 0, 0, 0)
bbox = im.getbbox()
im = im.crop(bbox)
side = max(im.size)
sq = Image.new('RGBA', (side, side), (0, 0, 0, 0))
sq.paste(im, ((side - im.size[0]) // 2, (side - im.size[1]) // 2))

def cells(img, n):
    """n x n by majority colour per cell (transparent wins only when it is the majority)."""
    s = img.size[0] / n
    p = img.load()
    out = Image.new('RGBA', (n, n))
    o = out.load()
    for j in range(n):
        for i in range(n):
            x0, y0, x1, y1 = int(i * s), int(j * s), int((i + 1) * s), int((j + 1) * s)
            c = Counter()
            for yy in range(y0, y1, max(1, (y1 - y0) // 6)):
                for xx in range(x0, x1, max(1, (x1 - x0) // 6)):
                    q = p[xx, yy]
                    c[(0, 0, 0, 0) if q[3] < 128 else (q[0] // 8 * 8, q[1] // 8 * 8, q[2] // 8 * 8, 255)] += 1
            o[i, j] = c.most_common(1)[0][0]
    return out

sizes = {}
for n in (16,):
    sizes[n] = cells(sq, n)
for n in (24, 32, 48, 64, 128, 256):
    sizes[n] = sq.resize((n, n), Image.LANCZOS)
sizes[256].save(f'{outdir}/harness-256.png')
sizes[32].save(f'{outdir}/tray-32.png')
sizes[16].save(f'{outdir}/tray-16.png')
sizes[256].save(f'{outdir}/harness.ico', sizes=[(n, n) for n in (16, 24, 32, 48, 64, 128, 256)],
                append_images=[sizes[n] for n in (16, 24, 32, 48, 64, 128)])
if len(sys.argv) > 3:  # a side-by-side preview at 8x / 8x / 4x / 1x
    prev = Image.new('RGBA', (16 * 8 + 32 * 8 + 48 * 4 + 256 + 60, 290), (255, 248, 255, 255))
    x = 10
    for n, k in ((16, 8), (32, 8), (48, 4), (256, 1)):
        prev.alpha_composite(sizes[n].resize((n * k, n * k), Image.NEAREST), (x, 10))
        x += n * k + 10
    prev.save(sys.argv[3])
print('ok', bbox, side)
