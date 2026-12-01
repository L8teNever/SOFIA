"""Erzeugt alle Sofia-App-Icons aus einer Vorlage.

    python3 scripts/make_icons.py

Gezeichnet wird in 4-facher Groesse und dann verkleinert (glatte Kanten).
Ausgabe nach static/icons/:
  icon-192/512.png           "any"  - abgerundetes Quadrat, transparenter Rand
  icon-maskable-192/512.png  "maskable" - vollflaechig, Motiv in der Safe-Zone
  apple-touch-icon(-180).png iOS - vollflaechig, ohne Transparenz (iOS rundet selbst)
  badge-96.png               Android-Benachrichtigung - nur Weiss auf transparent
  favicon.ico / favicon.svg  Browser-Tab
"""
from pathlib import Path
from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "static" / "icons"
SS = 4  # Supersampling
TOP = (124, 92, 196)     # Verlauf oben
BOTTOM = (79, 55, 139)   # Verlauf unten
ACCENT = (255, 193, 7)   # Lesezeichen


def bez(p0, p1, p2, n=40):
    return [((1-t)**2*p0[0] + 2*(1-t)*t*p1[0] + t*t*p2[0],
             (1-t)**2*p0[1] + 2*(1-t)*t*p1[1] + t*t*p2[1])
            for t in (i / n for i in range(n + 1))]


def book_pages(cx, cy, w):
    """Zwei Seiten eines offenen Buchs, symmetrisch, Breite w, Mitte (cx, cy)."""
    h = w * 0.62
    gap = w * 0.035
    lift = w * 0.07          # Aussenkanten liegen hoeher als der Falz
    top, bot = cy - h / 2, cy + h / 2
    pages = []
    for side in (-1, 1):
        sx = cx + side * gap
        ox = cx + side * w / 2
        mx = cx + side * w * 0.25
        upper = bez((sx, top + lift * 0.4), (mx, top - lift), (ox, top - lift * 0.2))
        lower = bez((ox, bot - lift * 0.2), (mx, bot - lift * 1.2), (sx, bot + lift * 0.4))
        pages.append(upper + lower)
    return pages, (top, bot, lift)


def draw_glyph(img, cx, cy, w, color=(255, 255, 255, 255), ribbon=True):
    d = ImageDraw.Draw(img)
    pages, (top, bot, lift) = book_pages(cx, cy, w)
    for p in pages:
        d.polygon(p, fill=color)
    # Zeilen auf den Seiten (in Hintergrundfarbe ausgespart wirkt zu unruhig,
    # daher leicht transparent auf den Seiten)
    if ribbon:
        line = (*BOTTOM, 70)
        lw = max(1, int(w * 0.03))
        for side in (-1, 1):
            for i in range(3):
                y = top + (bot - top) * (0.32 + i * 0.17)
                x0 = cx + side * w * 0.11
                x1 = cx + side * w * (0.38 if side < 0 else 0.25)  # rechts Platz fuers Lesezeichen
                d.line([(min(x0, x1), y), (max(x0, x1), y)], fill=line, width=lw)
        # Lesezeichen am rechten Blatt
        rx = cx + w * 0.30
        rw = w * 0.075
        ry0 = top - lift * 0.55
        ry1 = bot + w * 0.10
        d.polygon([(rx, ry0), (rx + rw, ry0), (rx + rw, ry1), (rx + rw / 2, ry1 - rw * 0.7), (rx, ry1)],
                  fill=(*ACCENT, 255))


def gradient(size):
    g = Image.new("RGBA", (size, size))
    d = ImageDraw.Draw(g)
    for y in range(size):
        t = y / (size - 1)
        c = tuple(int(TOP[i] + (BOTTOM[i] - TOP[i]) * t) for i in range(3))
        d.line([(0, y), (size, y)], fill=(*c, 255))
    return g


def render(size, kind):
    S = size * SS
    if kind == "any":
        bg = gradient(S)
        mask = Image.new("L", (S, S), 0)
        m = int(S * 0.06)
        ImageDraw.Draw(mask).rounded_rectangle([m, m, S - m, S - m], radius=int(S * 0.20), fill=255)
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        img.paste(bg, (0, 0), mask)
        draw_glyph(img, S / 2, S * 0.51, S * 0.56)
    elif kind == "maskable":
        img = gradient(S)
        draw_glyph(img, S / 2, S * 0.51, S * 0.50)   # bleibt im 80%-Kreis
    elif kind == "apple":
        img = gradient(S)
        draw_glyph(img, S / 2, S * 0.51, S * 0.60)
    elif kind == "badge":
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        draw_glyph(img, S / 2, S / 2, S * 0.86, ribbon=False)
    else:
        raise ValueError(kind)
    img = img.resize((size, size), Image.LANCZOS)
    if kind == "apple":
        img = img.convert("RGB")
    return img


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for s in (192, 512):
        render(s, "any").save(OUT / f"icon-{s}.png", optimize=True)
        render(s, "maskable").save(OUT / f"icon-maskable-{s}.png", optimize=True)
    apple = render(180, "apple")
    apple.save(OUT / "apple-touch-icon.png", optimize=True)
    apple.save(OUT / "apple-touch-icon-180.png", optimize=True)
    render(96, "badge").save(OUT / "badge-96.png", optimize=True)
    render(256, "any").save(OUT / "favicon.ico", sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
    print("Icons geschrieben nach", OUT)


if __name__ == "__main__":
    main()
