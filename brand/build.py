"""Regenerates the logo files in this folder, and the copies the desk's pages show, from the geometry below.

uv run --no-project --with fonttools,uharfbuzz,skia-pathops,cairosvg,pillow python build.py <Figtree[wght].ttf>
"""
import io, json, math, pathlib, shutil, sys
import cairosvg, uharfbuzz as hb
from PIL import Image
from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import OverlapMode, instantiateVariableFont

GREEN, BRASS, BRASS_LIGHT, WHITE, BLACK = "#12463B", "#C08216", "#E5A93C", "#FFFFFF", "#000000"
OUT = pathlib.Path(__file__).parent
PAGES = OUT.parent / "src/frontdesk/logo"   # what the desk's own pages show
SHOWN = {"favicon.ico": "web/favicon.ico", "favicon.svg": "web/favicon.svg", "apple-touch-icon.png": "web/apple-touch-icon.png",
         "logo.svg": "svg/front-desk-horizontal-color.svg", "logo-on-dark.svg": "svg/front-desk-horizontal-color-on-dark.svg"}
n = lambda v: f"{v:.2f}".rstrip("0").rstrip(".")


def circle(cx, cy, r):
    return f"M{n(cx-r)} {n(cy)}A{n(r)} {n(r)} 0 1 1 {n(cx+r)} {n(cy)}A{n(r)} {n(r)} 0 1 1 {n(cx-r)} {n(cy)}Z"


def dome(cx, top, r, bottom, c):
    l, rt, y = cx - r, cx + r, top + r
    return (f"M{n(l)} {n(y)}A{n(r)} {n(r)} 0 0 1 {n(rt)} {n(y)}V{n(bottom-c)}" +
            (f"A{n(c)} {n(c)} 0 0 1 {n(rt-c)} {n(bottom)}H{n(l+c)}A{n(c)} {n(c)} 0 0 1 {n(l)} {n(bottom-c)}Z" if c else "Z"))


def bar(x1, x2, y1, y2):
    r = (y2 - y1) / 2
    return f"M{n(x1+r)} {n(y1)}H{n(x2-r)}A{n(r)} {n(r)} 0 0 1 {n(x2-r)} {n(y2)}H{n(x1+r)}A{n(r)} {n(r)} 0 0 1 {n(x1+r)} {n(y1)}Z"


# button (the head), then bell and desk. Canvas 256; gaps 16; bar ends at x=16 and 240.
MARK = (circle(128, 53, 35), dome(128, 104, 80, 192, 8) + bar(16, 240, 208, 236))
# White on dark looks heavier, so the reversed drawing is slightly thinner.
MARK_REV = (circle(128, 53, 34), dome(128, 105, 78.5, 191, 8) + bar(17, 239, 209, 235))
# Every edge falls on a whole pixel at 16 px.
SMALL = (circle(128, 64, 32), dome(128, 112, 64, 176, 0) + bar(32, 224, 192, 224))


def wordmark(ttf):
    f = instantiateVariableFont(TTFont(ttf), {"wght": 600}, overlap=OverlapMode.REMOVE)
    b = io.BytesIO(); f.save(b)
    buf = hb.Buffer(); buf.add_str("Front Desk"); buf.guess_segment_properties()
    hb.shape(hb.Font(hb.Face(b.getvalue())), buf, {"kern": True})
    gs, order, cap = f.getGlyphSet(), f.getGlyphOrder(), f["OS/2"].sCapHeight

    def at(x0, base, height):
        """Ink starts at x0; returns path and right edge of the ink."""
        s, x = height / cap, 0
        pen, box = SVGPathPen(gs, ntos=n), BoundsPen(gs)
        items = []
        for i, p in zip(buf.glyph_infos, buf.glyph_positions):
            g = order[i.codepoint]; items.append((g, x)); x += p.x_advance - 6
        for g, gx in items: gs[g].draw(TransformPen(box, (1, 0, 0, 1, gx, 0)))
        off = box.bounds[0]
        for g, gx in items: gs[g].draw(TransformPen(pen, (s, 0, 0, -s, x0 + (gx - off) * s, base)))
        return pen.getCommands(), x0 + (box.bounds[2] - off) * s
    return at


def svg(w, h, parts, title="Front Desk", pre=""):
    body = "".join(f'<path fill="{c}" d="{d}"/>' for d, c in parts)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n(w)} {n(h)}" width="{n(w)}" height="{n(h)}" '
            f'role="img"><title>{title}</title>{pre}{body}</svg>\n')


def placed(mark, s, dx, dy, tile=None, rx=0, size=256, head=BRASS_LIGHT, body=WHITE):
    bg = f'<rect width="{size}" height="{size}" rx="{rx}" fill="{tile}"/>' if tile else ""
    g = f'<g transform="translate({n(dx)} {n(dy)}) scale({s})"><path fill="{head}" d="{mark[0]}"/><path fill="{body}" d="{mark[1]}"/></g>'
    return svg(size, size, [], pre=bg + g)


def write(path, text):
    p = OUT / path; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text); return text


def png(text, path, w, h=None):
    p = OUT / path; p.parent.mkdir(parents=True, exist_ok=True)
    cairosvg.svg2png(bytestring=text.encode(), write_to=str(p), output_width=w, output_height=h)


def main():
    word = wordmark(sys.argv[1])
    # horizontal: capitals run from the top of the bell to the bottom of the desk
    hd, hr = word(292, 236, 132)
    sd, sr = word(16, 388, 96)
    wd, wr = word(16, 160, 132)
    layouts = {
        "symbol": lambda m: (256, 256, m, None, 0),
        "horizontal": lambda m: (math.ceil(hr + 16), 256, m, hd, 0),
        "stacked": lambda m: (math.ceil(sr + 16), 408, m, sd, math.ceil(sr + 16) / 2 - 128),
        "wordmark": lambda m: (math.ceil(wr + 16), 180, None, wd, 0),
    }
    schemes = {  # head, bell and desk, words, drawing
        "color": (BRASS, GREEN, GREEN, MARK), "color-on-dark": (BRASS_LIGHT, WHITE, WHITE, MARK_REV),
        "green": (GREEN, GREEN, GREEN, MARK), "black": (BLACK, BLACK, BLACK, MARK), "white": (WHITE, WHITE, WHITE, MARK_REV),
    }
    for lay, fn in layouts.items():
        for sch, (head, body, words, m) in schemes.items():
            if lay == "wordmark" and sch.startswith("color"): continue
            w, h, mark, text, dx = fn(m)
            pre = ""
            if mark:
                t = f' transform="translate({n(dx)} 0)"' if dx else ""
                pre = f'<g{t}><path fill="{head}" d="{mark[0]}"/><path fill="{body}" d="{mark[1]}"/></g>'
            name = f"front-desk-{lay}-{sch}"
            s = write(f"svg/{name}.svg", svg(w, h, [(text, words)] if text else [], pre=pre))
            png(s, f"png/{name}.png", 1024 if lay in ("symbol", "stacked") else 1600)
            if sch in ("color", "black"):
                (OUT / "pdf").mkdir(exist_ok=True)
                cairosvg.svg2pdf(bytestring=s.encode(), write_to=str(OUT / f"pdf/{name}.pdf"))

    # icons
    fav = write("web/favicon.svg", placed(SMALL, 1, 0, 0, GREEN, 48))
    app = write("svg/front-desk-app-icon.svg", placed(MARK_REV, .68, 41, 41, GREEN, 56))
    full = placed(MARK_REV, .68, 41, 41, GREEN)
    mask = placed(MARK_REV, .6, 51.2, 51.2, GREEN)
    write("svg/front-desk-avatar.svg", mask); png(mask, "png/front-desk-avatar.png", 1024)
    png(app, "png/front-desk-app-icon.png", 1024)
    ims = []
    for z in (16, 32, 48):
        png(fav, f"web/favicon-{z}.png", z, z); ims.append(Image.open(OUT / f"web/favicon-{z}.png").convert("RGBA"))
    ims[-1].save(OUT / "web/favicon.ico", sizes=[(16, 16), (32, 32), (48, 48)], append_images=ims[:-1])
    png(full, "web/apple-touch-icon.png", 180); png(app, "web/icon-192.png", 192); png(app, "web/icon-512.png", 512)
    png(mask, "web/maskable-512.png", 512)
    write("web/site.webmanifest", json.dumps({
        "name": "Front Desk", "short_name": "Front Desk", "theme_color": GREEN, "background_color": WHITE, "display": "browser",
        "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"}, {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}]}, indent=2) + "\n")
    write("web/head.html", '<link rel="icon" href="/favicon.ico" sizes="48x48">\n<link rel="icon" href="/favicon.svg" type="image/svg+xml">\n'
          '<link rel="apple-touch-icon" href="/apple-touch-icon.png">\n<link rel="manifest" href="/site.webmanifest">\n'
          f'<meta name="theme-color" content="{GREEN}">\n')

    for name, made in SHOWN.items(): shutil.copyfile(OUT / made, PAGES / name)


main()
