"""Generate the tray / exe icon (purple rounded square with 弹)."""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
FONT_CANDIDATES = [
    Path("C:/Windows/Fonts/msyhbd.ttc"),
    Path("C:/Windows/Fonts/msyh.ttc"),
]


def _font(size: int):
    for path in FONT_CANDIDATES:
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def render(size: int) -> Image.Image:
    scale = 4
    big = size * scale
    img = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle(
        [0, 0, big - 1, big - 1],
        radius=int(big * 0.24),
        fill=(124, 92, 255, 255),
    )
    font = _font(int(big * 0.62))
    text = "弹"
    box = d.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    d.text(
        ((big - tw) / 2 - box[0], (big - th) / 2 - box[1]),
        text,
        font=font,
        fill=(255, 255, 255, 255),
    )
    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    sizes = (16, 24, 32, 48, 64, 128, 256)
    images = [render(s) for s in sizes]
    out_ico = HERE / "robot.ico"
    images[-1].save(
        out_ico,
        format="ICO",
        sizes=[(s, s) for s in sizes],
    )
    render(64).save(HERE / "tray.png")
    print("saved", out_ico, "and", HERE / "tray.png")


if __name__ == "__main__":
    main()
