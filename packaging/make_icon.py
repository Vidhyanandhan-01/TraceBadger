"""Make ece453lab/ui/icon.ico from packaging/icon.png. The build uses it for the exe and its shortcuts,
and the app uses it for the window and taskbar.

The black background around the rounded square is made transparent: only dark pixels connected to
the image border are removed, so dark areas inside the artwork stay.
Run: py packaging\\make_icon.py
"""
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter
from scipy import ndimage

HERE = Path(__file__).resolve().parent
SRC, ICO_OUT = HERE / "icon.png", HERE.parent / "ece453lab" / "ui" / "icon.ico"
SIZES = [16, 20, 24, 32, 40, 48, 64, 96, 128, 256]


def main():
    rgb = np.asarray(Image.open(SRC).convert("RGB")).astype(np.int16)
    dark = rgb.max(axis=2) < 24
    labels, _ = ndimage.label(dark)
    edge = np.unique(np.concatenate([labels[0], labels[-1], labels[:, 0], labels[:, -1]]))
    bg = np.isin(labels, edge[edge > 0])
    alpha = Image.fromarray(np.where(bg, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(1.2))
    img = Image.fromarray(rgb.astype(np.uint8)).convert("RGBA")
    img.putalpha(alpha)
    img = img.crop(img.getbbox())
    side = max(img.size)
    square = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    square.paste(img, ((side - img.width) // 2, (side - img.height) // 2))
    square.resize((256, 256), Image.LANCZOS).save(ICO_OUT, sizes=[(s, s) for s in SIZES])
    print(f"Wrote {ICO_OUT} ({len(SIZES)} sizes)")


if __name__ == "__main__":
    main()
