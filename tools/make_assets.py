"""Draws Bread's avatar and banners into assets/. Run: python tools/make_assets.py

Everything is drawn in code (Pillow), at 4x and scaled down for smooth edges, so the
art is reproducible and has no outside licence. Needs Pillow and the Poppins fonts
(any bold/regular TTF works: edit FONT_BOLD and FONT_REGULAR).
"""

import math
import random
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent / "assets"
FONT_BOLD = "/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf"
FONT_MEDIUM = "/usr/share/fonts/truetype/google-fonts/Poppins-Medium.ttf"
FONT_REGULAR = "/usr/share/fonts/truetype/google-fonts/Poppins-Regular.ttf"

SS = 3  # supersampling factor

# Palette
INK = (28, 18, 12)
DEEP = (47, 29, 18)
WARM = (92, 55, 28)
CRUST_DARK = (150, 82, 32)
CRUST = (205, 130, 52)
CRUST_LIGHT = (232, 170, 84)
CRUMB = (255, 240, 208)
GOLD = (255, 196, 92)
CREAM = (255, 246, 226)


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def vertical_gradient(size, top, bottom):
    w, h = size
    column = Image.new("RGB", (1, h))
    for y in range(h):
        column.putpixel((0, y), lerp(top, bottom, y / max(1, h - 1)))
    return column.resize((w, h))


def radial_glow(size, center, radius, color, strength=1.0):
    """An RGBA layer: a soft round glow."""
    w, h = size
    layer = Image.new("RGBA", (w, h), color + (0,))
    mask = Image.new("L", (w, h), 0)
    d = ImageDraw.Draw(mask)
    cx, cy = center
    d.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=int(255 * strength))
    mask = mask.filter(ImageFilter.GaussianBlur(radius / 2.2))
    layer.putalpha(mask)
    return layer


def superellipse(cx, cy, a, b, n, t0, t1, steps=240):
    pts = []
    for i in range(steps + 1):
        t = t0 + (t1 - t0) * i / steps
        c, s = math.cos(t), math.sin(t)
        x = cx + a * math.copysign(abs(c) ** (2 / n), c)
        y = cy + b * math.copysign(abs(s) ** (2 / n), s)
        pts.append((x, y))
    return pts


def loaf_outline(cx, cy, width, height):
    """A plump bread loaf: a domed top and a flatter, rounded bottom."""
    a = width / 2
    top = superellipse(cx, cy, a, height * 0.62, 2.7, math.pi, 2 * math.pi)  # y up
    bottom = superellipse(cx, cy, a, height * 0.38, 3.2, 0, math.pi)
    return top + bottom


def draw_loaf(size, cx, cy, width):
    """A loaf of bread as an RGBA layer of the given pixel size."""
    w, h = size
    height = width * 0.62
    outline = loaf_outline(cx, cy, width, height)

    mask = Image.new("L", size, 0)
    ImageDraw.Draw(mask).polygon(outline, fill=255)

    layer = Image.new("RGBA", size, (0, 0, 0, 0))

    # soft ground shadow
    shadow = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).ellipse(
        (cx - width * 0.46, cy + height * 0.30, cx + width * 0.46, cy + height * 0.52),
        fill=(0, 0, 0, 120),
    )
    layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(width * 0.035)))

    # crust body with a vertical gradient
    top_y, bottom_y = cy - height * 0.62, cy + height * 0.38
    body = vertical_gradient((w, h), CRUST_LIGHT, CRUST_DARK).convert("RGBA")
    body = body.crop((0, 0, w, h))
    gradient = Image.new("RGBA", size)
    gradient.paste(
        vertical_gradient((w, int(bottom_y - top_y)), CRUST_LIGHT, CRUST_DARK),
        (0, int(top_y)),
    )
    layer.paste(gradient, (0, 0), mask)

    # darker rim for depth
    rim = ImageChops.subtract(mask, mask.filter(ImageFilter.MinFilter(int(width * 0.03) | 1)))
    rim = rim.filter(ImageFilter.GaussianBlur(width * 0.008))
    dark = Image.new("RGBA", size, WARM + (255,))
    layer.paste(dark, (0, 0), rim.point(lambda v: int(v * 0.85)))

    # inner glow toward the top-left, like a window light
    glow = radial_glow(size, (cx - width * 0.16, cy - height * 0.34), width * 0.30, (255, 214, 140), 0.55)
    glow_mask = ImageChops.multiply(glow.getchannel("A"), mask)
    glow.putalpha(glow_mask)
    layer.alpha_composite(glow)

    # scoring cuts: three slanted ovals with a bright crumb inside
    for i, dx in enumerate((-0.23, 0.0, 0.23)):
        sx = cx + dx * width
        sy = cy - height * 0.36 + (0.03 * height if i == 1 else 0.0)
        cut_w, cut_h = width * 0.095, width * 0.30
        cut = Image.new("RGBA", (int(cut_w * 3), int(cut_h * 3)), (0, 0, 0, 0))
        cd = ImageDraw.Draw(cut)
        box = (cut_w * 0.9, cut_h * 0.9, cut_w * 2.1, cut_h * 2.1)
        cd.ellipse(box, fill=CRUST_DARK + (255,))
        inner = (box[0] + cut_w * 0.13, box[1] + cut_h * 0.05, box[2] - cut_w * 0.13, box[3] - cut_h * 0.09)
        cd.ellipse(inner, fill=CRUMB + (255,))
        glow_box = (box[0] + cut_w * 0.3, box[1] + cut_h * 0.2, box[2] - cut_w * 0.3, box[3] - cut_h * 0.35)
        cd.ellipse(glow_box, fill=(255, 252, 238, 255))
        cut = cut.rotate(-28, resample=Image.BICUBIC, expand=True)
        cut_mask_target = Image.new("RGBA", size, (0, 0, 0, 0))
        cut_mask_target.alpha_composite(cut, (int(sx - cut.width / 2), int(sy - cut.height / 2)))
        cut_alpha = ImageChops.multiply(cut_mask_target.getchannel("A"), mask)
        cut_mask_target.putalpha(cut_alpha)
        layer.alpha_composite(cut_mask_target)

    # specular highlight along the top
    spec = Image.new("RGBA", size, (0, 0, 0, 0))
    ImageDraw.Draw(spec).ellipse(
        (cx - width * 0.34, cy - height * 0.60, cx + width * 0.02, cy - height * 0.42),
        fill=(255, 255, 255, 70),
    )
    spec = spec.filter(ImageFilter.GaussianBlur(width * 0.02))
    spec.putalpha(ImageChops.multiply(spec.getchannel("A"), mask))
    layer.alpha_composite(spec)
    return layer


def sparkle(draw, x, y, r, color):
    """A four-pointed star."""
    pts = []
    for i in range(8):
        angle = math.pi / 4 * i - math.pi / 2
        radius = r if i % 2 == 0 else r * 0.28
        pts.append((x + radius * math.cos(angle), y + radius * math.sin(angle)))
    draw.polygon(pts, fill=color)


def crumbs(size, seed, count, area=None, sparkle_area=None):
    """Tiny dust specks and a few sparkles, as an RGBA layer."""
    rnd = random.Random(seed)
    w, h = size
    x0, y0, x1, y1 = area or (0, 0, w, h)
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    for _ in range(count):
        x, y = rnd.uniform(x0, x1), rnd.uniform(y0, y1)
        r = rnd.uniform(1.0, 3.2) * SS
        alpha = rnd.randint(40, 120)
        d.ellipse((x - r, y - r, x + r, y + r), fill=GOLD + (alpha,))
    sx0, sy0, sx1, sy1 = sparkle_area or (x0, y0, x1, y1)
    for _ in range(max(2, count // 14)):
        x, y = rnd.uniform(sx0, sx1), rnd.uniform(sy0, sy1)
        sparkle(d, x, y, rnd.uniform(6, 13) * SS, CREAM + (rnd.randint(110, 200),))
    return layer


def background(size, top=DEEP, bottom=INK):
    img = vertical_gradient(size, top, bottom).convert("RGBA")
    w, h = size
    img.alpha_composite(radial_glow(size, (w * 0.22, h * 0.42), h * 0.9, (214, 128, 40), 0.42))
    img.alpha_composite(radial_glow(size, (w * 0.92, h * 0.05), h * 0.8, (255, 190, 90), 0.16))
    return img


def font(path, px):
    return ImageFont.truetype(path, int(px * SS))


def text_with_shadow(img, xy, text, fnt, fill, shadow=(0, 0, 0, 130), offset=3, spacing=0):
    layer = Image.new("RGBA", img.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    x, y = xy
    d.text((x + offset * SS, y + offset * SS), text, font=fnt, fill=shadow)
    blurred = layer.filter(ImageFilter.GaussianBlur(3 * SS))
    img.alpha_composite(blurred)
    d = ImageDraw.Draw(img)
    d.text((x, y), text, font=fnt, fill=fill)


def frame(img, inset=14, color=GOLD, width=3, radius=26):
    """A thin golden inner border."""
    d = ImageDraw.Draw(img)
    s = SS
    d.rounded_rectangle(
        (inset * s, inset * s, img.width - inset * s, img.height - inset * s),
        radius=radius * s,
        outline=color + (150,),
        width=width * s,
    )


def finish(img, path, final_size, colors=None):
    out = img.convert("RGB").resize(final_size, Image.LANCZOS)
    if colors:
        out = out.quantize(colors=colors, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.FLOYDSTEINBERG)
    out.save(path, optimize=True)
    print(f"{path.name}: {final_size[0]}x{final_size[1]}, {path.stat().st_size // 1024} KB")


def arrows(draw, cx, cy, span, thick, color):
    """Two opposite arrows: the trade symbol."""
    h = thick
    head = thick * 1.9
    for direction, dy in ((1, -thick * 1.2), (-1, thick * 1.2)):
        x0, x1 = cx - span / 2, cx + span / 2
        if direction < 0:
            x0, x1 = x1, x0
        y = cy + dy
        shaft_end = x1 - direction * head * 0.6
        draw.rounded_rectangle(
            (min(x0, shaft_end), y - h / 2, max(x0, shaft_end), y + h / 2), radius=h / 2, fill=color
        )
        draw.polygon(
            [(x1, y), (x1 - direction * head, y - head * 0.62), (x1 - direction * head, y + head * 0.62)],
            fill=color,
        )


# ------------------------------------------------------------------ the assets


def make_avatar():
    size = 1024 * SS
    img = vertical_gradient((size, size), (58, 34, 19), (22, 14, 9)).convert("RGBA")
    img.alpha_composite(radial_glow((size, size), (size * 0.5, size * 0.52), size * 0.40, (255, 170, 70), 0.38))
    ring = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    ImageDraw.Draw(ring).ellipse(
        (size * 0.07, size * 0.07, size * 0.93, size * 0.93), outline=GOLD + (170,), width=int(10 * SS)
    )
    img.alpha_composite(ring)
    img.alpha_composite(crumbs((size, size), 7, 46))
    img.alpha_composite(draw_loaf((size, size), size * 0.5, size * 0.55, size * 0.74))
    sparkle(ImageDraw.Draw(img), size * 0.80, size * 0.24, 46 * SS, CREAM + (230,))
    sparkle(ImageDraw.Draw(img), size * 0.22, size * 0.3, 26 * SS, GOLD + (220,))
    finish(img, OUT / "bread_avatar.png", (1024, 1024))


def banner_base(w, h, seed, sparkle_x=(0.0, 1.0)):
    size = (w * SS, h * SS)
    img = background(size)
    area = (sparkle_x[0] * size[0], 0, sparkle_x[1] * size[0], size[1])
    img.alpha_composite(crumbs(size, seed, 70, sparkle_area=area))
    return img, size


def banner_title(img, size, title, subtitle, *, title_px, sub_px, x, loaf_cx, loaf_w, loaf_cy):
    img.alpha_composite(draw_loaf(size, loaf_cx, loaf_cy, loaf_w))
    text_with_shadow(img, (x, size[1] * 0.20), title, font(FONT_BOLD, title_px), CREAM + (255,))
    ImageDraw.Draw(img).text(
        (x + 4 * SS, size[1] * 0.20 + title_px * 1.42 * SS),
        subtitle,
        font=font(FONT_MEDIUM, sub_px),
        fill=GOLD + (255,),
    )


def make_panel_banner():
    w, h = 1200, 400
    img, size = banner_base(w, h, 11, sparkle_x=(0.8, 0.98))
    banner_title(
        img, size, "BREAD", "TRADE SAFELY  \u2022  BUILD TRUST",
        title_px=128, sub_px=29, x=480 * SS,
        loaf_cx=250 * SS, loaf_w=380 * SS, loaf_cy=210 * SS,
    )
    ImageDraw.Draw(img).text(
        (484 * SS, 322 * SS), "Offer  \u2022  Accept  \u2022  Vouch",
        font=font(FONT_REGULAR, 25), fill=CREAM + (200,),
    )
    frame(img)
    finish(img, OUT / "panel_banner.png", (w, h))


def slim_banner(name, title, subtitle, seed, accent):
    w, h = 1200, 260
    img, size = banner_base(w, h, seed, sparkle_x=(0.72, 0.97))
    img.alpha_composite(draw_loaf(size, 140 * SS, 138 * SS, 200 * SS))
    text_with_shadow(img, (290 * SS, 52 * SS), title, font(FONT_BOLD, 66), CREAM + (255,))
    ImageDraw.Draw(img).text((294 * SS, 150 * SS), subtitle, font=font(FONT_MEDIUM, 25), fill=accent + (255,))
    # trade arrows on the right
    arrows_layer = Image.new("RGBA", size, (0, 0, 0, 0))
    arrows(ImageDraw.Draw(arrows_layer), 1060 * SS, 130 * SS, 150 * SS, 16 * SS, accent + (255,))
    img.alpha_composite(arrows_layer.filter(ImageFilter.GaussianBlur(10 * SS)).point(lambda v: v // 2))
    arrows(ImageDraw.Draw(img), 1060 * SS, 130 * SS, 150 * SS, 16 * SS, accent + (255,))
    frame(img, inset=12, radius=22)
    finish(img, OUT / name, (w, h))


def make_bot_banner():
    # Discord's application banner is 680x240 (17:6); made at 2x.
    w, h = 1360, 480
    img, size = banner_base(w, h, 23, sparkle_x=(0.85, 0.98))
    banner_title(
        img, size, "Bread", "Safe trading for your server",
        title_px=170, sub_px=40, x=600 * SS,
        loaf_cx=330 * SS, loaf_w=470 * SS, loaf_cy=265 * SS,
    )
    frame(img, inset=16, radius=30)
    finish(img, OUT / "bread_bot_banner.png", (w, h))


def main():
    OUT.mkdir(exist_ok=True)
    make_avatar()
    make_panel_banner()
    slim_banner("trade_banner.png", "TRADE LISTING", "OFFER  \u2022  REQUEST  \u2022  TRADE", 31, GOLD)
    slim_banner("ticket_banner.png", "PRIVATE TICKET", "TRADE  \u2022  VOUCH  \u2022  DONE", 47, (140, 214, 160))
    make_bot_banner()


if __name__ == "__main__":
    main()
