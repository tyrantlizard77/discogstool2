"""Draw DiscogsTool's icons.

    .venv/bin/python3 packaging/make_icons.py

Writes, from code alone (Pillow, iconutil, tiffutil):
  packaging/AppIcon.icns   the app's icon: opaque, filling the whole canvas
  packaging/VolumeIcon.icns  the DMG's volume icon: the same art on the
                           macOS 11 grid (an 824/1024 rounded tile, shadow)
  icons/menubar.tiff       the menu-bar icon: a template image (black on
                           transparent, which macOS tints for light and dark
                           menu bars), 20 pt with 1x and 2x representations
  ext/shared/icons/icon-{16,32,48,96,128}.png
                           the browser extension's icons, which are also the
                           Chrome Web Store's (extension_icon)

The app icon is a record on a dark tile with a printed sleeve label in
front, in dt_label's orange.  prepare_chrome.sh draws the store's promo
tiles from the same art (promo_tile).

Why two: macOS 26 and later shrink an app icon with any transparency (the
grid's margin, or only rounded corners) into a grey frame, as a pre-26
icon.  Opaque full-canvas art is masked to the system's shape instead.
Avoiding the frame properly needs an Icon Composer icon compiled by Xcode's
actool, which the Command Line Tools lack.  The cost: macOS 15 shows the
full-bleed icon square.  Volume icons are never framed, so the DMG keeps
the rounded tile.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ORANGE = (214, 132, 74)          # the extension's disc, dt_label's accent
ORANGE_DARK = (160, 90, 40)
CREAM = (246, 240, 230)
INK = (38, 38, 42)
SS = 4                           # supersampling factor


def _vertical_gradient(size, top, bottom):
    w, h = size
    grad = Image.new("RGB", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        grad.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    return grad.resize((w, h))


def _circle_mask(size, cx, cy, r):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
    return m


def app_icon(px: int = 1024, full_bleed: bool = False) -> Image.Image:
    """The icon, drawn in 1024-unit grid coordinates.  On the grid: an
    824/1024 rounded tile with a soft shadow.  full_bleed: the tile alone,
    square and opaque, filling the canvas (see the module docstring)."""
    S = px * SS
    simple = px <= 32               # small sizes: no grooves, no label text
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))

    if full_bleed:
        u = S / 824                                  # the tile is the canvas
        org = 100 * u                                # grid position (0, 0)
        tile, radius = [0, 0, S, S], 0
    else:
        u = S / 1024                                 # one grid unit
        org = 0
        tile, radius = [100 * u, 100 * u, 924 * u, 924 * u], 185 * u
        shadow = Image.new("L", (S, S), 0)
        ImageDraw.Draw(shadow).rounded_rectangle(
            [tile[0], tile[1] + 12 * u, tile[2], tile[3] + 12 * u], radius, fill=110)
        shadow = shadow.filter(ImageFilter.GaussianBlur(22 * u))
        img.paste((0, 0, 0, 255), (0, 0), shadow)

    tile_mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(tile_mask).rounded_rectangle(tile, radius, fill=255)
    bg = _vertical_gradient((S, S), (58, 58, 64), (24, 24, 28)).convert("RGBA")
    img.paste(bg, (0, 0), tile_mask)

    # ── The record ───────────────────────────────────────────────────────────
    cx, cy, R = 470 * u - org, 468 * u - org, 318 * u
    rec = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(rec)
    d.ellipse([cx - R, cy - R, cx + R, cy + R], fill=(14, 14, 16, 255))
    # grooves: fine rings, with two wider gaps between "tracks"
    r = R * 0.97
    i = 0
    while r > R * 0.42 and not simple:
        shade = 30 if i % 2 else 22
        d.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(shade, shade, shade + 3, 255),
                  width=max(1, round(2 * u)))
        r -= 7 * u
        i += 1
    for frac in (() if simple else (0.80, 0.62)):
        rg = R * frac
        d.ellipse([cx - rg, cy - rg, cx + rg, cy + rg], outline=(8, 8, 10, 255),
                  width=round(7 * u))

    # sheen: two opposite soft wedges, as light catches the grooves
    sheen = Image.new("L", (S, S), 0)
    sd = ImageDraw.Draw(sheen)
    for start in (-62, 118):
        sd.pieslice([cx - R, cy - R, cx + R, cy + R], start, start + 34, fill=70)
    sheen = sheen.filter(ImageFilter.GaussianBlur(26 * u))
    sheen = ImageChops.multiply(sheen, _circle_mask((S, S), cx, cy, R * 0.99))
    rec.paste((255, 255, 255, 255), (0, 0), sheen)
    # a faint rim, so the record's edge holds against the dark tile
    ImageDraw.Draw(rec).ellipse([cx - R, cy - R, cx + R, cy + R], outline=(78, 78, 86, 255),
                                width=round(4 * u))

    # centre label, spindle hole
    rl = R * 0.36
    label = _vertical_gradient((S, S), (226, 146, 86), (196, 112, 58)).convert("RGBA")
    rec.paste(label, (0, 0), _circle_mask((S, S), cx, cy, rl))
    d = ImageDraw.Draw(rec)
    d.ellipse([cx - rl, cy - rl, cx + rl, cy + rl], outline=ORANGE_DARK + (255,),
              width=round(5 * u))
    rr = rl * 0.62
    d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=ORANGE_DARK + (110,),
              width=round(3 * u))
    rh = R * 0.045
    d.ellipse([cx - rh, cy - rh, cx + rh, cy + rh], fill=(30, 30, 34, 255))
    img.alpha_composite(rec)

    # ── The printed label, tilted, in front ──────────────────────────────────
    lw, lh = 330 * u, 216 * u
    tag = Image.new("RGBA", (round(lw), round(lh)), (0, 0, 0, 0))
    td = ImageDraw.Draw(tag)
    td.rounded_rectangle([0, 0, lw - 1, lh - 1], 22 * u, fill=CREAM + (255,))
    pad = 28 * u
    if simple:
        td.rounded_rectangle([pad, pad, lw - pad, pad + 34 * u], 10 * u, fill=INK + (255,))
        td.rounded_rectangle([pad, lh - pad - 34 * u, lw * 0.6, lh - pad], 10 * u,
                             fill=ORANGE + (255,))
    else:
        _label_detail(td, lw, lh, pad, u)

    tag = tag.rotate(-9, resample=Image.BICUBIC, expand=True)
    tx, ty = round(520 * u - org), round(560 * u - org)
    tag_shadow = Image.new("L", (S, S), 0)
    tag_shadow.paste(tag.getchannel("A").point(lambda a: a * 0.55),
                     (tx + round(6 * u), ty + round(14 * u)))
    tag_shadow = tag_shadow.filter(ImageFilter.GaussianBlur(14 * u))
    tag_shadow = ImageChops.multiply(tag_shadow, tile_mask)
    img.paste((0, 0, 0, 255), (0, 0), tag_shadow)
    # composited, not pasted: paste() would blend the alpha channel too,
    # leaving the label's antialiased edge see-through (and the app icon
    # no longer opaque)
    layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    layer.paste(tag, (tx, ty))
    img.alpha_composite(layer)

    return img.resize((px, px), Image.LANCZOS)


def _label_detail(td, lw, lh, pad, u):
    """Artist, title and track rows as bars, BPMs in orange, a QR code."""
    # header: artist and title, as bars
    td.rounded_rectangle([pad, pad, pad + 210 * u, pad + 30 * u], 8 * u, fill=INK + (255,))
    td.rounded_rectangle([pad, pad + 44 * u, pad + 150 * u, pad + 64 * u], 6 * u,
                         fill=INK + (150,))
    # track rows, each with an orange BPM figure on the right
    y = pad + 92 * u
    for wfrac in (0.62, 0.48, 0.56):
        td.rounded_rectangle([pad, y, pad + wfrac * 300 * u, y + 14 * u], 5 * u,
                             fill=INK + (190,))
        td.rounded_rectangle([lw - pad - 44 * u, y, lw - pad, y + 14 * u], 5 * u,
                             fill=ORANGE + (255,))
        y += 32 * u
    # QR code: three finder squares
    q = 58 * u
    qx, qy = lw - pad - q, pad
    f = q * 3 / 7
    for fx, fy in ((qx, qy), (qx + q - f, qy), (qx, qy + q - f)):
        td.rectangle([fx, fy, fx + f, fy + f], fill=INK + (255,))
        td.rectangle([fx + f / 3 - u, fy + f / 3 - u, fx + 2 * f / 3 + u, fy + 2 * f / 3 + u],
                     fill=CREAM + (255,))
        td.rectangle([fx + f * 0.42, fy + f * 0.42, fx + f * 0.58, fy + f * 0.58],
                     fill=INK + (255,))
    td.rectangle([qx + q - f * 0.7, qy + q - f * 0.7, qx + q, qy + q], fill=INK + (255,))


def menubar_icon(px: int) -> Image.Image:
    """The app icon reduced to a template (black on transparent, which macOS
    tints for light and dark menu bars): a record with two groove arcs and
    its label hole cut out, and the tilted sleeve label in front, separated
    by a gap.  `px` is 20 (1x) or 40 (2x)."""
    S = px * SS * 4
    m = Image.new("L", (S, S), 0)
    d = ImageDraw.Draw(m)
    cx, cy, R = S * 0.40, S * 0.40, S * 0.37
    d.ellipse([cx - R, cy - R, cx + R, cy + R], fill=255)
    gap = S * 0.05
    box = lambda r: [cx - r, cy - r, cx + r, cy + r]
    d.arc(box(R * 0.72), 200, 250, fill=0, width=round(gap))
    d.arc(box(R * 0.72), 20, 70, fill=0, width=round(gap))
    d.ellipse(box(R * 0.40), outline=0, width=round(gap))
    d.ellipse(box(R * 0.10), fill=0)

    # the label: a tilted card, cut out with a gap around it, two lines on it
    lw, lh = S * 0.40, S * 0.27
    card = Image.new("L", (round(lw + 2 * gap), round(lh + 2 * gap)), 0)
    cd = ImageDraw.Draw(card)
    cd.rounded_rectangle([0, 0, card.width - 1, card.height - 1], gap * 1.6, fill=1)
    cd.rounded_rectangle([gap, gap, gap + lw, gap + lh], gap, fill=2)
    line = gap * 0.9
    for i, frac in enumerate((0.7, 0.45)):
        y = gap + lh * (0.28 + 0.34 * i)
        cd.rounded_rectangle([gap * 2.2, y, gap * 2.2 + lw * frac, y + line], line / 2, fill=1)
    card = card.rotate(-9, resample=Image.NEAREST, expand=True)
    ox, oy = round(S * 0.44), round(S * 0.54)
    assert ox + card.width <= S and oy + card.height <= S, "label off the edge"
    cut = Image.new("L", (S, S), 0)
    cut.paste(card.point(lambda v: 255 if v else 0), (ox, oy))
    fill = Image.new("L", (S, S), 0)
    fill.paste(card.point(lambda v: 255 if v == 2 else 0), (ox, oy))
    m = ImageChops.subtract(m, cut)
    m = ImageChops.lighter(m, fill)

    m = m.resize((px, px), Image.LANCZOS)
    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    img.putalpha(m)
    return img


def _rounded(img: Image.Image, frac: float) -> Image.Image:
    """img with its corners rounded to frac of its width (antialiased)."""
    w = img.width
    mask = Image.new("L", (w * SS, w * SS), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w * SS - 1, w * SS - 1], frac * w * SS, fill=255)
    out = img.copy()
    out.putalpha(ImageChops.multiply(img.getchannel("A"), mask.resize((w, w), Image.LANCZOS)))
    return out


def extension_icon(px: int) -> Image.Image:
    """The browser extension's icon: the app's tile, rounded, on transparency.

    From 48 px up the tile is 3/4 of the canvas, as the Chrome Web Store asks
    (96 px of artwork inside 128, 16 px of transparent padding), with a faint
    light glow because the tile is dark (also the store's advice).  The 16
    and 32 px toolbar sizes fill the canvas: padding there only shrinks it.
    """
    if px <= 32:
        return _rounded(app_icon(px, full_bleed=True), 0.2)
    art = round(px * 0.75)
    pad = (px - art) // 2
    img = Image.new("RGBA", (px, px), (0, 0, 0, 0))
    glow = Image.new("L", (px, px), 0)
    ImageDraw.Draw(glow).rounded_rectangle([pad, pad, pad + art - 1, pad + art - 1],
                                           art * 0.22, fill=90)
    glow = glow.filter(ImageFilter.GaussianBlur(px / 40))
    img.paste((255, 255, 255, 255), (0, 0), glow)
    img.alpha_composite(_rounded(app_icon(art, full_bleed=True), 0.22), (pad, pad))
    return img


def promo_tile(width: int, height: int) -> Image.Image:
    """A Chrome Web Store promo tile: the app's tile, with its shadow, on
    saturated orange, filling the whole region and with no text (the store's
    advice for tiles).  RGB: the tiles take no transparency."""
    bg = _vertical_gradient((width, height), (232, 150, 84), (176, 92, 40)).convert("RGBA")
    side = round(height * 0.78)
    art = _rounded(app_icon(side, full_bleed=True), 0.22)
    x, y = (width - side) // 2, (height - side) // 2
    shadow = Image.new("L", (width, height), 0)
    ImageDraw.Draw(shadow).rounded_rectangle([x, y + side // 40, x + side, y + side + side // 40],
                                             side * 0.22, fill=120)
    bg.paste((60, 24, 0, 255), (0, 0), shadow.filter(ImageFilter.GaussianBlur(side / 30)))
    bg.alpha_composite(art, (x, y))
    return bg.convert("RGB")


def _icns(out: str, draw, work: str) -> None:
    """Every size macOS asks for, the small ones drawn simplified."""
    iconset = os.path.join(work, os.path.basename(out).replace(".icns", ".iconset"))
    os.makedirs(iconset)
    big = draw(1024)
    for pt in (16, 32, 128, 256, 512):
        for scale in (1, 2):
            px = pt * scale
            img = big if px == 1024 else draw(px) if px <= 64 else big.resize((px, px), Image.LANCZOS)
            img.save(os.path.join(iconset, f"icon_{pt}x{pt}" + ("@2x" if scale == 2 else "") + ".png"))
    subprocess.run(["iconutil", "-c", "icns", "-o", out, iconset], check=True)
    print(f"  {out}")


def main() -> None:
    work = tempfile.mkdtemp()
    try:
        _icns(os.path.join(ROOT, "packaging", "AppIcon.icns"),
              lambda px: app_icon(px, full_bleed=True), work)
        _icns(os.path.join(ROOT, "packaging", "VolumeIcon.icns"), app_icon, work)

        os.makedirs(os.path.join(ROOT, "icons"), exist_ok=True)
        one, two = os.path.join(work, "menubar.png"), os.path.join(work, "menubar@2x.png")
        menubar_icon(20).save(one)
        menubar_icon(40).save(two)
        tiff = os.path.join(ROOT, "icons", "menubar.tiff")
        subprocess.run(["tiffutil", "-cathidpicheck", one, two, "-out", tiff],
                       check=True, capture_output=True)
        print(f"  {tiff}")
        ext = os.path.join(ROOT, "ext", "shared", "icons")
        for px in (16, 32, 48, 96, 128):
            path = os.path.join(ext, f"icon-{px}.png")
            extension_icon(px).save(path)
            print(f"  {path}")
        if len(sys.argv) > 1:                     # a preview directory
            app_icon(1024, full_bleed=True).save(os.path.join(sys.argv[1], "AppIcon-1024.png"))
            app_icon(1024).save(os.path.join(sys.argv[1], "VolumeIcon-1024.png"))
            menubar_icon(40).save(os.path.join(sys.argv[1], "menubar@2x.png"))
    finally:
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
