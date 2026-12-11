"""アプリのアイコン(.ico)を生成する。

小さいサイズは縮小に任せると黄色のハイライト帯が消えてしまうので、
16/32px 用に要素を絞った簡略版を別に描いて ICO へ同梱する。
"""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).with_name("pdfnote.ico")
PNG = Path(__file__).with_name("pdfnote_preview.png")

PAGE = (252, 251, 247)
EDGE = (45, 52, 66)
FOLD = (206, 212, 222)
HILITE = (255, 199, 36)
HILITE_INK = (110, 82, 12)
LINE = (150, 158, 172)
ACCENT = (37, 99, 235)


def build_large(s: int = 256) -> Image.Image:
    """通常サイズ。ページ・折り返し・本文行・ハイライト帯・背表紙。"""
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    m, fold = 34, 74
    x0, y0, x1, y1 = m, 20, s - m, s - 20

    d.polygon(
        [(x0, y0), (x1 - fold, y0), (x1, y0 + fold), (x1, y1), (x0, y1)],
        fill=PAGE, outline=EDGE, width=7,
    )
    d.polygon([(x1 - fold, y0), (x1, y0 + fold), (x1 - fold, y0 + fold)],
              fill=FOLD, outline=EDGE, width=7)

    lx0, lx1 = x0 + 28, x1 - 28
    d.rounded_rectangle([lx0, 124, lx1, 137], 6, fill=LINE)
    d.rounded_rectangle([lx0, 196, lx1 - 34, 209], 6, fill=LINE)

    # ハイライト帯 ＝ このアプリの主役
    d.rounded_rectangle([lx0 - 6, 148, lx1 - 18, 178], 8, fill=HILITE)
    d.rounded_rectangle([lx0, 156, lx1 - 46, 169], 6, fill=HILITE_INK)

    d.rounded_rectangle([x0 - 1, y0 + 26, x0 + 13, y1 - 26], 6, fill=ACCENT)
    return img


def build_small(s: int) -> Image.Image:
    """16/32px 用。ページの輪郭・背表紙・太い黄色帯だけに削ぎ落とす。"""
    k = s / 16.0
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def r(v: float) -> float:
        return v * k

    x0, y0, x1, y1 = r(2), r(1), r(14), r(15)
    fold = r(4)
    w = max(1, int(round(r(1))))

    d.polygon(
        [(x0, y0), (x1 - fold, y0), (x1, y0 + fold), (x1, y1), (x0, y1)],
        fill=PAGE, outline=EDGE, width=w,
    )
    d.line([(x1 - fold, y0), (x1 - fold, y0 + fold), (x1, y0 + fold)],
           fill=EDGE, width=w)
    # 太い帯を1本だけ。これが残れば何のアプリか分かる。
    d.rectangle([x0 + r(1.5), r(7), x1 - r(1.5), r(9.5)], fill=HILITE)
    # 背表紙
    d.rectangle([x0, y0 + r(1), x0 + r(1.5), y1 - r(1)], fill=ACCENT)
    return img


def main() -> None:
    large = build_large()
    frames = {
        256: large,
        64: large.resize((64, 64), Image.LANCZOS),
        48: large.resize((48, 48), Image.LANCZOS),
        32: build_small(32),
        16: build_small(16),
    }
    sizes = sorted(frames, reverse=True)
    base = frames[sizes[0]]
    base.save(
        OUT, format="ICO",
        sizes=[(s, s) for s in sizes],
        append_images=[frames[s] for s in sizes[1:]],
    )

    # 実寸の見え方を並べて確認する（4倍に拡大したものも添える）
    pad, gap = 12, 20
    strip = Image.new("RGBA", (520, 300), (255, 255, 255, 255))
    x = pad
    for s in sizes:
        f = frames[s]
        strip.paste(f, (x, pad + (256 - s) // 2), f)
        x += s + gap
    x += 10
    for s in (32, 16):
        big = frames[s].resize((s * 4, s * 4), Image.NEAREST)
        strip.paste(big, (x, 200), big)
        x += s * 4 + gap
    strip.save(PNG)
    print("saved:", OUT)
    print("preview:", PNG)


if __name__ == "__main__":
    main()
