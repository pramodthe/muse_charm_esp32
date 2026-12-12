#!/usr/bin/env python3
"""Turn Nodel's mascot renders into frames and anchors for the firmware's Nodel build.

Nodel's mascot (the astronaut from `Mascot XI - build script.py`) is rendered
through its `Device` camera at this board's size, 368 x 448, as transparent
PNGs with the face drawn in. This writes them the way `pack_frames.py` reads
Muse's: baseline JPEGs on black (the AMOLED's black is off) and an
anchors.json with the clip table and one row of anchors per frame.

    python3 tools/nodel_frames.py "<Mascot XI assets>/frames" assets/nodel

Needs Pillow (Apple's /usr/bin/python3 has it). Only the clips the firmware
plays are kept, in the firmware's names; Nodel's renders run at 12 frames a
second.

The face is in the frames, so the firmware's Nodel build draws no eyes or
mouth; the anchors still place the thought cloud and "z z Z" by the head and
tell taps on the face from taps on the body. They follow the pink visor from
frame to frame, which is an estimate: good to a few pixels, which is enough
for those, not for drawing a face.
"""
import json
import os
import sys

from PIL import Image

# The firmware's clips (behavior.c looks them up by name), with clips.h flags:
# 1 loops, 2 is picked by the board's tilt, 4 holds its last frame.
CLIPS = [("idle", 1), ("wave", 0), ("giggle", 0), ("cheer", 0), ("lean", 2), ("dizzy", 0), ("listen", 4),
         ("squeeze", 4)]
FPS = 12
SIZE = (368, 448)
QUALITY = 85

# Measured on the resting frame (idle/f_000.png): the eyes' and mouth's centres, as fractions of the visor's box.
REST_EYES = [(121.0, 190.0), (228.0, 190.0)]
REST_MOUTH = (174.0, 215.0)
BELLY = [172, 290]           # the chest light: a tap there is a tap on the belly
EYE_SIZE = [30, 34]          # the eyes' size at rest, in pixels


def visor_box(im):
    """Return the pink visor's box in `im`, ignoring stray pixels.

    Args:
        im: An RGBA frame, e.g. Image.open("idle/f_000.png").

    Returns:
        (left, top, right, bottom) in pixels; None if no visor is in the frame.
    """
    px = im.load()
    xs, ys = [], []
    for y in range(0, im.size[1], 2):
        for x in range(0, im.size[0], 2):
            r, g, b, a = px[x, y]
            if a > 200 and r > 180 and r - g > 15 and r - b > 8:
                xs.append(x)
                ys.append(y)
    if len(xs) < 50:
        return None
    xs.sort()
    ys.sort()
    k = len(xs) // 50              # drop the outer 2% on each side
    return xs[k], ys[k], xs[-1 - k], ys[-1 - k]


def anchors_for(box, rest):
    """Return one anchors row for a frame whose visor is `box`.

    Args:
        box: The frame's visor box, from visor_box().
        rest: The resting frame's visor box.

    Returns:
        [eye_l_x, eye_l_y, eye_r_x, eye_r_y, mouth_x, mouth_y, roll, expression] in pixels,
        as anchors.json holds them; roll 0 and expression 0 (normal).
    """
    def place(p):
        fx = (p[0] - rest[0]) / (rest[2] - rest[0])
        fy = (p[1] - rest[1]) / (rest[3] - rest[1])
        return [round(box[0] + fx * (box[2] - box[0]), 1), round(box[1] + fy * (box[3] - box[1]), 1)]
    return place(REST_EYES[0]) + place(REST_EYES[1]) + place(REST_MOUTH) + [0.0, 0]


def main(src, out):
    """Write `out`/frames/f_NNN.jpg and `out`/anchors.json from the renders in `src`.

    Args:
        src: The renders' folder, with one folder of f_NNN.png per clip.
        out: Where to write, e.g. "assets/nodel"; its old frames are replaced.
    """
    frames_dir = os.path.join(out, "frames")
    os.makedirs(frames_dir, exist_ok=True)
    for old in os.listdir(frames_dir):
        if old.endswith(".jpg"):
            os.remove(os.path.join(frames_dir, old))
    rest = visor_box(Image.open(os.path.join(src, "idle", "f_000.png")).convert("RGBA"))
    meta = {"width": SIZE[0], "height": SIZE[1], "clips": [], "frames": [], "belly": BELLY,
            "rest_eye_size": EYE_SIZE, "character": "nodel"}
    n = 0
    for name, flags in CLIPS:
        files = sorted(f for f in os.listdir(os.path.join(src, name)) if f.endswith(".png"))
        meta["clips"].append({"name": name, "first": n, "count": len(files), "fps": FPS, "flags": flags})
        last = rest
        for f in files:
            im = Image.open(os.path.join(src, name, f)).convert("RGBA")
            assert im.size == SIZE, "%s/%s is %s, not %s" % (name, f, im.size, SIZE)
            box = visor_box(im) or last          # a frame with the visor hidden keeps the last place
            last = box
            meta["frames"].append(anchors_for(box, rest))
            black = Image.new("RGB", SIZE, (0, 0, 0))
            black.paste(im, mask=im.split()[3])
            black.save(os.path.join(frames_dir, "f_%03d.jpg" % n), "JPEG", quality=QUALITY, progressive=False,
                       optimize=True)
            n += 1
    with open(os.path.join(out, "anchors.json"), "w") as f:
        json.dump(meta, f, indent=1)
    size = sum(os.path.getsize(os.path.join(frames_dir, x)) for x in os.listdir(frames_dir))
    print("%d frames, %d clips, %.1f MB of JPEG -> %s" % (n, len(CLIPS), size / 1e6, out))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
