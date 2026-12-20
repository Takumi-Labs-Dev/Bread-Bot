"""Draws Bread's pixel-art avatar, banners and icons into assets/.

Run: python tools/make_assets.py   (needs only Pillow)

Every picture is drawn on a tiny canvas, one pixel at a time, then enlarged with
nearest-neighbour scaling so the pixels stay crisp. The lettering uses a 5x7 bitmap font
defined below, so no font files are needed and the art has no outside licence.
"""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "assets"

# ---------------------------------------------------------------- palette (cozy, warm)
NIGHT_TOP = (36, 22, 38)
NIGHT_BOT = (66, 38, 46)
WALL_A = (74, 44, 48)
WALL_B = (96, 58, 54)
WOOD_DARK = (74, 44, 24)
WOOD = (122, 76, 40)
WOOD_LIGHT = (166, 108, 58)
WOOD_HI = (205, 145, 80)
OUTLINE = (62, 32, 20)
CRUST_DARK = (176, 100, 40)
CRUST = (214, 134, 56)
CRUST_LIGHT = (240, 176, 92)
CRUST_HI = (252, 214, 140)
CRUMB = (255, 240, 205)
BLUSH = (244, 143, 140)
EYE = (46, 26, 30)
GOLD = (255, 205, 90)
GOLD_DARK = (214, 150, 48)
GOLD_HI = (255, 243, 176)
CREAM = (255, 244, 224)
PINK = (236, 110, 128)
PINK_DARK = (176, 68, 96)
MINT = (140, 214, 164)
MINT_DARK = (70, 150, 110)
SKY_A = (30, 30, 70)
SKY_B = (52, 44, 96)
MOON = (255, 240, 190)
WARM_LIGHT = (255, 190, 100)

# ---------------------------------------------------------------- 5x7 bitmap font
_FONT_ROWS = {
    "A": "01110 10001 10001 11111 10001 10001 10001",
    "B": "11110 10001 10001 11110 10001 10001 11110",
    "C": "01110 10001 10000 10000 10000 10001 01110",
    "D": "11110 10001 10001 10001 10001 10001 11110",
    "E": "11111 10000 10000 11110 10000 10000 11111",
    "F": "11111 10000 10000 11110 10000 10000 10000",
    "G": "01110 10001 10000 10111 10001 10001 01111",
    "H": "10001 10001 10001 11111 10001 10001 10001",
    "I": "01110 00100 00100 00100 00100 00100 01110",
    "J": "00111 00010 00010 00010 00010 10010 01100",
    "K": "10001 10010 10100 11000 10100 10010 10001",
    "L": "10000 10000 10000 10000 10000 10000 11111",
    "M": "10001 11011 10101 10101 10001 10001 10001",
    "N": "10001 11001 10101 10011 10001 10001 10001",
    "O": "01110 10001 10001 10001 10001 10001 01110",
    "P": "11110 10001 10001 11110 10000 10000 10000",
    "Q": "01110 10001 10001 10001 10101 10010 01101",
    "R": "11110 10001 10001 11110 10100 10010 10001",
    "S": "01111 10000 10000 01110 00001 00001 11110",
    "T": "11111 00100 00100 00100 00100 00100 00100",
    "U": "10001 10001 10001 10001 10001 10001 01110",
    "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 11011 10001",
    "X": "10001 10001 01010 00100 01010 10001 10001",
    "Y": "10001 10001 01010 00100 00100 00100 00100",
    "Z": "11111 00001 00010 00100 01000 10000 11111",
    " ": "00000 00000 00000 00000 00000 00000 00000",
    ".": "00000 00000 00000 00000 00000 01100 01100",
    "-": "00000 00000 00000 11111 00000 00000 00000",
    "!": "00100 00100 00100 00100 00100 00000 00100",
    "*": "00000 00100 10101 01110 10101 00100 00000",
    "+": "00000 00100 00100 11111 00100 00100 00000",
    # a small centred dot, used as a separator
    "~": "00000 00000 00000 01100 01100 00000 00000",
}
FONT = {ch: [row for row in rows.split()] for ch, rows in _FONT_ROWS.items()}


def text_width(text, scale=1):
    return (len(text) * 6 - 1) * scale


def draw_text(img, x, y, text, color, scale=1, shadow=None):
    """Draw text with the bitmap font. shadow is a colour for a one-pixel drop shadow."""
    px = img.load()

    def put(ox, oy, col):
        for sy in range(scale):
            for sx in range(scale):
                cx, cy = ox + sx, oy + sy
                if 0 <= cx < img.width and 0 <= cy < img.height:
                    px[cx, cy] = col

    for layer_color, off in ((shadow, 1 if scale <= 2 else 2), (color, 0)):
        if layer_color is None:
            continue
        cx = x
        for ch in text.upper():
            for r, row in enumerate(FONT.get(ch, FONT[" "])):
                for c, bit in enumerate(row):
                    if bit == "1":
                        put(cx + c * scale + off, y + r * scale + off, layer_color)
            cx += 6 * scale


# ---------------------------------------------------------------- pixel helpers
BAYER = [[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]]


def mix(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def dither_pick(a, b, t, x, y):
    """Ordered dithering: mostly a when t is small, mostly b when t is large."""
    return b if t * 16 > BAYER[y % 4][x % 4] + 0.5 else a


def new_canvas(w, h):
    return Image.new("RGB", (w, h), (0, 0, 0))


def cozy_wall(w, h, lamp=None, bands=6):
    """A night-time wall: banded gradient with ordered dithering, and a warm lamp glow."""
    img = new_canvas(w, h)
    px = img.load()
    for y in range(h):
        t = y / max(1, h - 1) * (bands - 1)
        lo = int(t)
        frac = t - lo
        top = mix(NIGHT_TOP, NIGHT_BOT, lo / (bands - 1))
        bot = mix(NIGHT_TOP, NIGHT_BOT, min(bands - 1, lo + 1) / (bands - 1))
        for x in range(w):
            px[x, y] = dither_pick(top, bot, frac, x, y)
    if lamp:
        lx, ly, radius = lamp
        for y in range(h):
            for x in range(w):
                d = ((x - lx) ** 2 + ((y - ly) * 1.3) ** 2) ** 0.5
                if d < radius:
                    level = int((1 - d / radius) * 5)  # 0..4 clean rings, like classic pixel glow
                    if level:
                        px[x, y] = mix(px[x, y], WARM_LIGHT, level * 0.075)
    return img


def sprite_mask(w, h, painter):
    mask = Image.new("L", (w, h), 0)
    painter(ImageDraw.Draw(mask))
    return mask


def outline_of(mask):
    """1px outline just outside a mask."""
    w, h = mask.size
    out = Image.new("L", (w, h), 0)
    m, o = mask.load(), out.load()
    for y in range(h):
        for x in range(w):
            if m[x, y]:
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and m[nx, ny]:
                    o[x, y] = 255
                    break
    return out


def paste_sprite(canvas, sprite, x, y):
    """sprite is RGBA; fully transparent pixels are skipped (no blending, pixel art)."""
    px, sp = canvas.load(), sprite.load()
    for sy in range(sprite.height):
        for sx in range(sprite.width):
            r, g, b, a = sp[sx, sy]
            cx, cy = x + sx, y + sy
            if a and 0 <= cx < canvas.width and 0 <= cy < canvas.height:
                px[cx, cy] = (r, g, b)


# ---------------------------------------------------------------- sprites
def loaf(width=40, face=True):
    """The Bread mascot: a plump loaf with scoring marks, rosy cheeks and a little smile."""
    height = int(width * 0.68)
    pad = 2
    w, h = width + pad * 2, height + pad * 2 + 1
    box = (pad, pad, pad + width - 1, pad + height - 1)

    def paint(d):
        d.rounded_rectangle(box, radius=int(height * 0.48), fill=255)

    mask = sprite_mask(w, h, paint)
    line = outline_of(mask)
    sp = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    spx, m, ol = sp.load(), mask.load(), line.load()
    top, bottom = pad, pad + height - 1
    for y in range(h):
        for x in range(w):
            if ol[x, y]:
                spx[x, y] = OUTLINE + (255,)
            elif m[x, y]:
                # light from the top left: rounded rings of shade, not flat stripes
                dx = (x - (pad + width * 0.34)) / width
                dy = (y - (pad + height * 0.22)) / height
                dist = (dx * dx * 0.9 + dy * dy * 1.6) ** 0.5
                if dist < 0.16:
                    col = CRUST_HI
                elif dist < 0.34:
                    col = CRUST_LIGHT
                elif dist < 0.60:
                    col = CRUST
                else:
                    col = CRUST_DARK
                spx[x, y] = col + (255,)
    # scoring marks: three short slanted cuts on the dome
    for i in range(3):
        sx = pad + int(width * (0.26 + 0.24 * i))
        sy = pad + int(height * 0.14)
        for k in range(max(4, int(height * 0.28))):
            x, y = sx + k // 2, sy + k
            if 0 <= x < w - 1 and 0 <= y < h and m[x, y]:
                spx[x, y] = CRUMB + (255,)
                if m[min(w - 1, x + 1), y] and k % 3 != 0:
                    spx[x + 1, y] = CRUST_HI + (255,)
        if 0 <= sx - 1 < w and m[sx - 1, sy]:
            spx[sx - 1, sy + 1] = CRUST_DARK + (255,)
    if face:
        cy = pad + int(height * 0.50)
        eye_w, eye_h = (3, 4) if width >= 50 else (2, 3)
        for ex in (pad + int(width * 0.28), pad + int(width * 0.68)):
            for dy in range(eye_h):
                for dx in range(eye_w):
                    spx[ex + dx, cy + dy] = EYE + (255,)
            spx[ex, cy] = CREAM + (255,)  # eye glint
        cheek = 3 if width >= 50 else 2
        for bx in (pad + int(width * 0.16), pad + int(width * 0.76)):
            for dx in range(cheek + 1):
                spx[bx + dx, cy + eye_h] = BLUSH + (255,)
                spx[bx + dx, cy + eye_h + 1] = BLUSH + (255,)
        mx = pad + int(width * 0.45)
        for dx, dy in ((0, 0), (1, 1), (2, 1), (3, 1), (4, 0)) if width >= 50 else ((0, 0), (1, 1), (2, 1), (3, 0)):
            spx[mx + dx, cy + eye_h + dy] = EYE + (255,)
    return sp


def sparkle_sprite(size=5, color=GOLD_HI):
    sp = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    px = sp.load()
    c = size // 2
    for i in range(size):
        px[c, i] = color + (255,)
        px[i, c] = color + (255,)
    px[c, c] = CREAM + (255,)
    return sp


def heart_sprite(color=PINK, dark=PINK_DARK):
    rows = [" ## ## ", "#######", "#######", " ##### ", "  ###  ", "   #   "]
    sp = Image.new("RGBA", (7, 6), (0, 0, 0, 0))
    px = sp.load()
    for y, row in enumerate(rows):
        for x, ch in enumerate(row):
            if ch == "#":
                px[x, y] = (color if y < 3 else dark) + (255,)
    return sp


def window(w, h):
    """A little night window with a moon, stars and a wooden frame."""
    img = new_canvas(w, h)
    px = img.load()
    for y in range(h):
        for x in range(w):
            px[x, y] = dither_pick(SKY_A, SKY_B, y / h, x, y)
    # moon
    mx, my = int(w * 0.68), int(h * 0.28)
    for y in range(-5, 6):
        for x in range(-5, 6):
            if x * x + y * y <= 25 and (x + 2) ** 2 + (y - 1) ** 2 > 18:
                px[mx + x, my + y] = MOON
    for sx, sy in ((6, 7), (14, 18), (w - 9, 12), (10, h - 22), (w - 12, h - 18), (20, 8)):
        px[sx, sy] = CREAM
        if sx > 1:
            px[sx - 1, sy] = SKY_B
    # cross bars and frame
    d = ImageDraw.Draw(img)
    d.rectangle((w // 2 - 1, 0, w // 2, h - 1), fill=WOOD)
    d.rectangle((0, h // 2 - 1, w - 1, h // 2), fill=WOOD)
    d.rectangle((0, 0, w - 1, h - 1), outline=WOOD_LIGHT)
    d.rectangle((1, 1, w - 2, h - 2), outline=WOOD)
    d.rectangle((0, 0, w - 1, 0), fill=WOOD_HI)
    d.line((0, h - 1, w - 1, h - 1), fill=WOOD_DARK)
    return img


def plank_frame(img, thickness=3):
    """A wooden border with gold corner studs."""
    w, h = img.size
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, w - 1, h - 1), outline=OUTLINE)
    for i in range(1, thickness):
        col = WOOD_LIGHT if i == 1 else WOOD
        d.rectangle((i, i, w - 1 - i, h - 1 - i), outline=col)
    d.rectangle((1, 1, w - 2, 1), fill=WOOD_HI)
    d.rectangle((thickness, thickness, w - 1 - thickness, h - 1 - thickness), outline=WOOD_DARK)
    for cx, cy in ((2, 2), (w - 3, 2), (2, h - 3), (w - 3, h - 3)):
        d.point((cx, cy), fill=GOLD)


def counter(img, y, height=None):
    """A wooden counter along the bottom, with plank lines."""
    w, h = img.size
    d = ImageDraw.Draw(img)
    height = height or (h - y)
    d.rectangle((0, y, w - 1, y + height), fill=WOOD)
    d.rectangle((0, y, w - 1, y), fill=WOOD_HI)
    d.rectangle((0, y + 1, w - 1, y + 1), fill=WOOD_LIGHT)
    for x in range(0, w, 23):
        d.line((x, y + 2, x, y + height), fill=WOOD_DARK)
    d.line((0, y + 5, w - 1, y + 5), fill=WOOD_DARK)


def trade_icon():
    """32x32: a round wooden coin with two arrows trading places."""
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((1, 1, 30, 30), fill=OUTLINE + (255,))
    d.ellipse((2, 2, 29, 29), fill=GOLD_DARK + (255,))
    d.ellipse((3, 3, 28, 28), fill=GOLD + (255,))
    d.ellipse((5, 5, 26, 26), fill=WOOD + (255,))
    d.ellipse((6, 6, 25, 25), fill=WOOD_DARK + (255,))
    d.ellipse((6, 6, 25, 25), fill=(104, 62, 34, 255))
    # highlight arc
    for x, y in ((7, 12), (7, 11), (8, 9), (9, 8), (11, 7), (12, 7)):
        d.point((x, y), fill=GOLD_HI + (255,))
    # arrows
    def arrow(y, left_to_right):
        x0, x1 = 9, 22
        d.rectangle((x0, y, x1, y + 1), fill=CREAM + (255,))
        if left_to_right:
            tip = x1 + 1
            pts = [(tip + 1, y), (tip - 3, y - 3), (tip - 3, y + 4)]
        else:
            tip = x0 - 1
            pts = [(tip - 1, y), (tip + 3, y - 3), (tip + 3, y + 4)]
        d.polygon(pts, fill=CREAM + (255,))
        d.point((x0 + 2 if left_to_right else x1 - 2, y + 1), fill=CRUST_HI + (255,))
    arrow(11, True)
    arrow(19, False)
    return img


def vouched_badge():
    """32x32: a gold rosette with a check mark and two ribbon tails."""
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # ribbon tails
    for x0, x1, tip in ((8, 14, 11), (17, 23, 20)):
        d.polygon([(x0, 20), (x1, 20), (x1, 30), (tip, 27), (x0, 30)], fill=PINK_DARK + (255,))
        d.polygon([(x0 + 1, 20), (x1 - 1, 20), (x1 - 1, 28), (tip, 25), (x0 + 1, 28)], fill=PINK + (255,))
    # scalloped rosette: a circle with bumps
    cx, cy = 16, 13
    import math
    for k in range(12):
        a = k / 12 * 2 * math.pi
        bx, by = cx + 9.5 * math.cos(a), cy + 9.5 * math.sin(a)
        d.ellipse((bx - 3.2, by - 3.2, bx + 3.2, by + 3.2), fill=OUTLINE + (255,))
    d.ellipse((cx - 11, cy - 11, cx + 11, cy + 11), fill=OUTLINE + (255,))
    for k in range(12):
        a = k / 12 * 2 * math.pi
        bx, by = cx + 9.5 * math.cos(a), cy + 9.5 * math.sin(a)
        d.ellipse((bx - 2.2, by - 2.2, bx + 2.2, by + 2.2), fill=GOLD + (255,))
    d.ellipse((cx - 10, cy - 10, cx + 10, cy + 10), fill=GOLD + (255,))
    d.ellipse((cx - 8, cy - 8, cx + 8, cy + 8), fill=GOLD_DARK + (255,))
    d.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=MINT + (255,))
    d.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=MINT_DARK + (255,))
    # check mark
    for x, y in ((11, 13), (12, 14), (13, 15), (14, 16), (15, 15), (16, 14), (17, 13), (18, 12), (19, 11)):
        d.point((x, y), fill=CREAM + (255,))
        d.point((x, y + 1), fill=CREAM + (255,))
    # glint
    for x, y in ((10, 8), (11, 7), (10, 7)):
        d.point((x, y), fill=GOLD_HI + (255,))
    return img


# ---------------------------------------------------------------- emoji sprites (32x32)
GLASS = (170, 214, 236)
GLASS_DARK = (96, 150, 196)
BLUE = (88, 132, 214)
BLUE_DARK = (52, 84, 160)
BLUE_LIGHT = (140, 178, 240)
PAPER = (255, 244, 224)
PAPER_DARK = (222, 198, 160)
INKLINE = (150, 104, 70)


def canvas32():
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    return img, ImageDraw.Draw(img)


def rgba(c):
    return tuple(c) + (255,)


def gift_icon():
    img, d = canvas32()
    d.rectangle((3, 12, 28, 29), fill=rgba(OUTLINE))
    d.rectangle((4, 13, 27, 28), fill=rgba(PINK_DARK))
    d.rectangle((4, 13, 27, 26), fill=rgba(PINK))
    d.rectangle((2, 8, 29, 14), fill=rgba(OUTLINE))
    d.rectangle((3, 9, 28, 13), fill=rgba(PINK))
    d.rectangle((3, 9, 28, 9), fill=rgba((255, 160, 176)))
    d.rectangle((14, 9, 17, 28), fill=rgba(GOLD))  # ribbon
    d.rectangle((14, 9, 14, 28), fill=rgba(GOLD_HI))
    d.rectangle((16, 9, 17, 28), fill=rgba(GOLD_DARK))
    for box in ((8, 2, 15, 8), (16, 2, 23, 8)):  # bow loops
        d.ellipse(box, fill=rgba(OUTLINE))
        d.ellipse((box[0] + 1, box[1] + 1, box[2] - 1, box[3] - 1), fill=rgba(GOLD))
    d.rectangle((13, 5, 18, 9), fill=rgba(OUTLINE))
    d.rectangle((14, 6, 17, 8), fill=rgba(GOLD_DARK))
    return img


def search_icon():
    img, d = canvas32()
    d.polygon([(19, 21), (22, 18), (30, 26), (27, 29)], fill=rgba(OUTLINE))  # handle
    d.polygon([(20, 21), (22, 19), (28, 25), (26, 27)], fill=rgba(WOOD_LIGHT))
    d.ellipse((2, 2, 23, 23), fill=rgba(OUTLINE))
    d.ellipse((4, 4, 21, 21), fill=rgba(GOLD_DARK))
    d.ellipse((5, 5, 20, 20), fill=rgba(GLASS))
    d.ellipse((5, 5, 20, 20), outline=rgba(GLASS_DARK))
    for x, y in ((8, 9), (8, 8), (9, 7), (10, 7), (11, 6)):
        d.point((x, y), fill=rgba(CREAM))
    return img


def star_icon():
    import math
    img, d = canvas32()
    cx, cy = 16, 17
    pts = []
    for i in range(10):
        r = 15 if i % 2 == 0 else 6.5
        a = math.pi / 5 * i - math.pi / 2
        pts.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    d.polygon(pts, fill=rgba(OUTLINE))
    inner = []
    for i in range(10):
        r = 12.5 if i % 2 == 0 else 5
        a = math.pi / 5 * i - math.pi / 2
        inner.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    d.polygon(inner, fill=rgba(GOLD))
    for x, y in ((14, 9), (15, 8), (14, 12), (13, 13), (10, 15), (11, 15)):
        d.point((x, y), fill=rgba(GOLD_HI))
    return img


def hourglass_icon():
    img, d = canvas32()
    d.polygon([(7, 5), (24, 5), (24, 7), (17, 16), (24, 25), (24, 27), (7, 27), (7, 25), (14, 16), (7, 7)], fill=rgba(OUTLINE))
    d.polygon([(9, 7), (22, 7), (16, 15), (15, 15)], fill=rgba(GLASS))
    d.polygon([(15, 17), (16, 17), (22, 25), (9, 25)], fill=rgba(GLASS))
    d.polygon([(11, 22), (20, 22), (22, 25), (9, 25)], fill=rgba(GOLD))
    d.polygon([(13, 8), (18, 8), (16, 10), (15, 10)], fill=rgba(GOLD))
    d.line((15, 11, 15, 21), fill=rgba(GOLD_DARK))
    for y in (2, 27):
        d.rectangle((4, y, 27, y + 2), fill=rgba(OUTLINE))
        d.rectangle((5, y + 1, 26, y + 1), fill=rgba(WOOD_LIGHT))
    return img


def scroll_icon():
    img, d = canvas32()
    d.rectangle((7, 4, 24, 28), fill=rgba(OUTLINE))
    d.rectangle((8, 5, 23, 27), fill=rgba(PAPER))
    d.rectangle((22, 5, 23, 27), fill=rgba(PAPER_DARK))
    for y in (9, 13, 17, 21):
        d.line((11, y, 20 if y != 21 else 16, y), fill=rgba(INKLINE))
    for y in (2, 26):  # the rolled ends
        d.rectangle((4, y, 27, y + 3), fill=rgba(OUTLINE))
        d.rectangle((5, y + 1, 26, y + 2), fill=rgba(WOOD_LIGHT))
        d.rectangle((5, y + 1, 26, y + 1), fill=rgba(WOOD_HI))
    return img


def shield_icon():
    img, d = canvas32()
    pts = [(16, 2), (28, 6), (28, 16), (16, 30), (4, 16), (4, 6)]
    d.polygon(pts, fill=rgba(OUTLINE))
    d.polygon([(16, 4), (26, 7), (26, 15), (16, 27), (6, 15), (6, 7)], fill=rgba(BLUE))
    d.polygon([(16, 4), (16, 27), (6, 15), (6, 7)], fill=rgba(BLUE_LIGHT))
    d.polygon([(16, 4), (26, 7), (26, 15), (16, 27)], fill=rgba(BLUE))
    d.polygon([(21, 14), (26, 15), (16, 27), (19, 21)], fill=rgba(BLUE_DARK))
    for x, y in ((11, 14), (12, 15), (13, 16), (14, 17), (15, 16), (16, 15), (17, 14), (18, 13), (19, 12)):
        d.point((x, y), fill=rgba(CREAM))
        d.point((x, y + 1), fill=rgba(CREAM))
    return img


def ticket_icon():
    img, d = canvas32()
    d.rectangle((2, 8, 29, 24), fill=rgba(OUTLINE))
    d.rectangle((3, 9, 28, 23), fill=rgba(GOLD))
    d.rectangle((3, 9, 28, 10), fill=rgba(GOLD_HI))
    d.rectangle((3, 22, 28, 23), fill=rgba(GOLD_DARK))
    for cy in (16,):
        d.ellipse((-3, cy - 4, 4, cy + 4), fill=(0, 0, 0, 0))
        d.ellipse((27, cy - 4, 34, cy + 4), fill=(0, 0, 0, 0))
    for y in range(10, 23, 3):
        d.point((21, y), fill=rgba(OUTLINE))
        d.point((21, y + 1), fill=rgba(OUTLINE))
    d.polygon([(11, 12), (12, 15), (15, 15), (13, 17), (14, 20), (11, 18), (8, 20), (9, 17), (7, 15), (10, 15)], fill=rgba(PINK))
    d.line((24, 13, 26, 13), fill=rgba(OUTLINE))
    d.line((24, 16, 26, 16), fill=rgba(OUTLINE))
    d.line((24, 19, 26, 19), fill=rgba(OUTLINE))
    return img


def calendar_icon():
    img, d = canvas32()
    d.rectangle((3, 5, 28, 29), fill=rgba(OUTLINE))
    d.rectangle((4, 6, 27, 28), fill=rgba(PAPER))
    d.rectangle((4, 6, 27, 12), fill=rgba(PINK))
    d.rectangle((4, 6, 27, 7), fill=rgba((255, 160, 176)))
    d.rectangle((4, 12, 27, 12), fill=rgba(PINK_DARK))
    for x in (9, 21):
        d.rectangle((x, 2, x + 1, 8), fill=rgba(OUTLINE))
        d.rectangle((x, 3, x, 7), fill=rgba(CREAM))
    for row in range(3):
        for col in range(4):
            x, y = 7 + col * 5, 15 + row * 4
            d.rectangle((x, y, x + 2, y + 1), fill=rgba(INKLINE if (row, col) != (1, 2) else PINK))
    return img


def loaf_icon():
    img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    mascot = loaf(28)
    img.paste(mascot, ((32 - mascot.width) // 2, 32 - mascot.height - 3), mascot)
    return img


def emoji_set():
    """The icons Bread uploads as application emojis, by short name."""
    return {
        "trade": trade_icon(),
        "vouched": vouched_badge(),
        "gift": gift_icon(),
        "search": search_icon(),
        "loaf": loaf_icon(),
        "star": star_icon(),
        "hourglass": hourglass_icon(),
        "scroll": scroll_icon(),
        "shield": shield_icon(),
        "ticket": ticket_icon(),
        "calendar": calendar_icon(),
    }


# ---------------------------------------------------------------- scenes
SCALE = 4


def save(img, name, scale):
    big = img.resize((img.width * scale, img.height * scale), Image.NEAREST)
    path = OUT / name
    big.save(path, optimize=True)
    print(f"{name}: {big.width}x{big.height}, {path.stat().st_size // 1024} KB")


def scatter_stars(img, seed, box, count):
    import random
    rnd = random.Random(seed)
    x0, y0, x1, y1 = box
    px = img.load()
    for _ in range(count):
        x, y = rnd.randint(x0, x1), rnd.randint(y0, y1)
        if rnd.random() < 0.3:
            paste_sprite(img, sparkle_sprite(5, GOLD_HI), x - 2, y - 2)
        else:
            px[x, y] = rnd.choice((CREAM, GOLD_HI, (200, 170, 140)))


def make_avatar():
    w = 128
    img = cozy_wall(w, w, lamp=(64, 64, 80))
    scatter_stars(img, 5, (8, 8, 119, 50), 14)
    counter(img, 96, 32)
    # a soft plate under the loaf
    d = ImageDraw.Draw(img)
    d.rectangle((20, 93, 107, 96), fill=CREAM)
    d.rectangle((22, 97, 105, 98), fill=(214, 190, 160))
    sprite = loaf(68)
    paste_sprite(img, sprite, (w - sprite.width) // 2, 93 - sprite.height + 3)
    paste_sprite(img, heart_sprite(), 98, 30)
    paste_sprite(img, sparkle_sprite(7), 24, 34)
    paste_sprite(img, sparkle_sprite(5), 104, 66)
    save(img, "bread_avatar.png", 8)


def hanging_lights(img, y, count, seed=1):
    """A string of warm bulbs along the top."""
    d = ImageDraw.Draw(img)
    w = img.width
    for i in range(count):
        x = int((i + 0.5) * w / count)
        sag = int(3 * (1 - abs((x - w / 2) / (w / 2)) ** 2))
        yy = y + 1 + sag
        d.point((x, yy - 1), fill=WOOD_DARK)
        for dx, dy in ((0, 0), (0, 1), (-1, 1), (1, 1), (0, 2)):
            d.point((x + dx, yy + dy), fill=GOLD if (i % 2) else WARM_LIGHT)
        d.point((x, yy + 1), fill=GOLD_HI)
    d.line([(x, y + int(3 * (1 - abs((x - w / 2) / (w / 2)) ** 2))) for x in range(0, w, 2)], fill=WOOD_DARK)


def scene(w, h, seed, lamp_x):
    img = cozy_wall(w, h, lamp=(lamp_x, h * 0.55, h * 0.95))
    return img


def make_panel_banner():
    w, h = 300, 100
    img = scene(w, h, 2, 60)
    hanging_lights(img, 3, 14)
    win = window(44, 62)
    img.paste(win, (246, 10))
    counter(img, 82, 18)
    mascot = loaf(56)
    paste_sprite(img, mascot, 12, 82 - mascot.height + 3)
    draw_text(img, 82, 22, "BREAD", CREAM, scale=4, shadow=OUTLINE)
    draw_text(img, 83, 56, "TRADE SAFELY ~ BUILD TRUST", GOLD, scale=1, shadow=OUTLINE)
    draw_text(img, 83, 68, "OFFER ~ ACCEPT ~ VOUCH", (230, 200, 170), scale=1, shadow=OUTLINE)
    paste_sprite(img, heart_sprite(), 222, 24)
    paste_sprite(img, sparkle_sprite(5), 72, 16)
    paste_sprite(img, sparkle_sprite(7), 232, 60)
    plank_frame(img)
    save(img, "panel_banner.png", SCALE)


def slim_banner(name, title, subtitle, icon):
    w, h = 300, 65
    img = scene(w, h, 3, 40)
    counter(img, 54, 11)
    mascot = loaf(30)
    paste_sprite(img, mascot, 9, 54 - mascot.height + 3)
    draw_text(img, 58, 14, title, CREAM, scale=2, shadow=OUTLINE)
    draw_text(img, 59, 34, subtitle, GOLD, scale=1, shadow=OUTLINE)
    paste_sprite(img, icon, w - 50, 10)
    paste_sprite(img, sparkle_sprite(5), w - 60, 8)
    paste_sprite(img, sparkle_sprite(5), w - 14, 40)
    plank_frame(img)
    save(img, name, SCALE)


def make_bot_banner():
    w, h = 340, 120
    img = scene(w, h, 4, 74)
    hanging_lights(img, 4, 16)
    win = window(44, 74)
    img.paste(win, (286, 16))
    counter(img, 100, 20)
    mascot = loaf(70)
    paste_sprite(img, mascot, 14, 100 - mascot.height + 3)
    draw_text(img, 104, 28, "BREAD", CREAM, scale=5, shadow=OUTLINE)
    draw_text(img, 106, 72, "SAFE TRADING FOR YOUR SERVER", GOLD, scale=1, shadow=OUTLINE)
    paste_sprite(img, heart_sprite(), 262, 34)
    paste_sprite(img, sparkle_sprite(7), 96, 20)
    plank_frame(img)
    save(img, "bread_bot_banner.png", SCALE)


def make_emoji():
    folder = OUT / "emoji"
    folder.mkdir(exist_ok=True)
    for key, sprite in emoji_set().items():
        path = folder / f"bread_{key}.png"
        sprite.resize((128, 128), Image.NEAREST).save(path, optimize=True)
        print(f"emoji/{path.name}: 128x128, {path.stat().st_size / 1024:.1f} KB")


def main():
    OUT.mkdir(exist_ok=True)
    make_avatar()
    make_panel_banner()
    slim_banner("trade_banner.png", "TRADE LISTING", "OFFER ~ REQUEST ~ TRADE", trade_icon())
    slim_banner("ticket_banner.png", "PRIVATE TICKET", "TRADE ~ VOUCH ~ DONE", vouched_badge())
    make_bot_banner()
    make_emoji()


if __name__ == "__main__":
    main()
