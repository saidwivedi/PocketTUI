#!/usr/bin/env python3
"""Make the README's pictures out of the landing page's screenshots.

GitHub strips the CSS that rounds and shades the shots on the page, so the
README links to files with the corners, the shadows and the phone-over-desktop
overlap drawn in. landing_shots.mjs runs this after a full set of shots.
"""

import argparse
import os

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = os.path.dirname(os.path.abspath(__file__))
ASSETS = os.path.join(ROOT, "assets", "landing_assets")

ROUND = ["sessions", "keybar", "viewer", "viewer-video"]
ROUND_RADIUS = 96

# The hero pair: the page's --hair, --shadow-card and --shadow-phone at two
# pixels to the CSS one. A shadow is (offset down, blur, opacity).
COMBO_SIZE = (3016, 1884)
DESKTOP_AT, DESKTOP_RADIUS = (210, 322), 45
PHONE_AT, PHONE_RADIUS = (2130, 210), 82
PHONE_SIZE = (676, 1464)
BORDER = 2
COMBOS = {
    "": {
        "hair": (46, 42, 33), "shade": (0, 0, 0),
        "desktop": [(48, 140, 0.55), (4, 16, 0.40)], "phone": [(36, 88, 0.65)],
    },
    "-light": {
        "hair": (236, 230, 216), "shade": (90, 80, 60),
        "desktop": [(36, 88, 0.16), (2, 6, 0.10)], "phone": [(28, 64, 0.22)],
    },
}


def corner_mask(size, radius, inset=0):
    """A rounded rectangle, drawn at four times the size for smooth corners."""
    w, h = size[0] * 4, size[1] * 4
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (inset * 4, inset * 4, w - 1 - inset * 4, h - 1 - inset * 4),
        radius=(radius - inset) * 4, fill=255)
    return mask.resize(size, Image.LANCZOS)


def rounded(path, radius):
    im = Image.open(path).convert("RGBA")
    im.putalpha(corner_mask(im.size, radius))
    return im


def place(canvas, im, pos, radius, shadows, shade, hair):
    """im on canvas at pos, over its shadows and under a hairline border."""
    for down, blur, opacity in shadows:
        alpha = Image.new("L", canvas.size, 0)
        alpha.paste(im.getchannel("A").point(lambda a: round(a * opacity)),
                    (pos[0], pos[1] + down))
        shadow = Image.new("RGBA", canvas.size, shade + (0,))
        # CSS's blur is twice the deviation that Pillow asks for.
        shadow.putalpha(alpha.filter(ImageFilter.GaussianBlur(blur / 2)))
        canvas.alpha_composite(shadow)
    canvas.alpha_composite(im, pos)
    ring = Image.new("RGBA", im.size, hair + (0,))
    ring.putalpha(ImageChops.subtract(corner_mask(im.size, radius),
                                      corner_mask(im.size, radius, BORDER)))
    canvas.alpha_composite(ring, pos)


def combo(desktop_path, phone_path, look):
    canvas = Image.new("RGBA", COMBO_SIZE, look["shade"] + (0,))
    desktop = rounded(desktop_path, DESKTOP_RADIUS)
    phone = rounded(phone_path, PHONE_RADIUS)
    phone_radius = PHONE_RADIUS * PHONE_SIZE[0] / phone.width
    phone = phone.resize(PHONE_SIZE, Image.LANCZOS)
    place(canvas, desktop, DESKTOP_AT, DESKTOP_RADIUS,
          look["desktop"], look["shade"], look["hair"])
    place(canvas, phone, PHONE_AT, phone_radius,
          look["phone"], look["shade"], look["hair"])
    return canvas


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--shots", default=ASSETS, help="folder of the screenshots")
    p.add_argument("--out", default=ASSETS, help="folder to write to")
    args = p.parse_args()

    def shot(name):
        return os.path.join(args.shots, name + ".png")

    def save(im, name):
        path = os.path.join(args.out, name + ".png")
        im.save(path, optimize=True)
        print("  %s  %dx%d" % ((os.path.basename(path),) + im.size))

    os.makedirs(args.out, exist_ok=True)
    for name in ROUND:
        # The viewer shots are only taken when their media is at hand.
        if os.path.exists(shot(name)):
            save(rounded(shot(name), ROUND_RADIUS), name + "-round")
    for twin, look in COMBOS.items():
        save(combo(shot("hero-desktop" + twin), shot("hero-phone" + twin), look),
             "hero-combo" + twin + "-shadow-round")


if __name__ == "__main__":
    main()
