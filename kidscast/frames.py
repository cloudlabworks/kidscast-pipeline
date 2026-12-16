"""Frames organ: deterministic local still renderer (Pillow; no GPU, network or paid API)."""
import hashlib
import json
import math
from pathlib import Path
import random

from kidscast import cli

try:
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
except ImportError:  # Pillow is used only by this organ.
    Image = None

SHOTS = cli.PROJECT / "data/seeds/fireflies-shots.json"
FRAMINGS = ("wide", "medium", "close", "reaction")
SCENES = ("patch", "diagram", "meadow", "finale")
MOTIONS = ("zoom-in", "zoom-out", "pan-left", "pan-right")
W, H = 1920, 1080          # still size; the editor pans/zooms inside it to 1280x720
SS = 2                     # supersampling factor for smooth edges
GLOW_DIV = 4               # glow layer is rendered small and scaled up by ffmpeg
OUT_W, OUT_H = 1280, 720
CAPTION_H = 200            # caption strip, overlaid at y = OUT_H - CAPTION_H
FONTS = ("/System/Library/Fonts/Supplemental/Arial Rounded Bold.ttf",
         "/System/Library/Fonts/Helvetica.ttc")
SPEAKER_COLORS = {"Flicker": (255, 196, 92), "Glow": (200, 170, 255)}

# Palette: cute Halloween at night. Nothing is carved, sharp-toothed or dark-scary.
SKY_TOP, SKY_BOTTOM = (22, 18, 58), (64, 52, 122)
HILL_BACK, HILL_FRONT = (34, 74, 70), (40, 96, 72)
PUMPKIN, PUMPKIN_RIDGE, STEM = (247, 146, 44), (226, 118, 30), (86, 128, 58)
FACE, CHEEK = (96, 48, 20), (255, 150, 150)
LIGHT, LIGHT_CORE = (222, 255, 120), (250, 255, 210)


def require_pillow():
    if Image is None:
        raise ImportError("The Frames organ needs Pillow, its only third-party dependency: pip install Pillow")


def validate_shots(shots, script):
    """Structural check: one shot per script line, in order, with known framing, scene and motion."""
    if not isinstance(shots, dict) or not isinstance(shots.get("shots"), list):
        raise ValueError("Shot list must be an object with a shots array.")
    if shots.get("question") != script.get("question"):
        raise ValueError("Shot list belongs to a different question.")
    items = shots["shots"]
    if len(items) != len(script["lines"]):
        raise ValueError("Shot list needs exactly one shot per script line.")
    for n, shot in enumerate(items):
        if not isinstance(shot, dict) or shot.get("line_index") != n:
            raise ValueError("Shots must cover line_index 0..N-1 in order.")
        if shot.get("framing") not in FRAMINGS:
            raise ValueError("Unknown shot framing: " + str(shot.get("framing")))
        if shot.get("scene") not in SCENES:
            raise ValueError("Unknown shot scene: " + str(shot.get("scene")))
        if shot["scene"] != "patch" and shot["framing"] not in ("wide", "medium"):
            raise ValueError("Diagram, meadow and finale scenes use wide or medium framing.")
        if shot.get("motion") not in MOTIONS:
            raise ValueError("Unknown shot motion: " + str(shot.get("motion")))
        text = shot.get("description", "")
        if not isinstance(text, str) or not text.isprintable() or not 1 <= len(text) <= 200:
            raise ValueError("Shot description must be 1-200 printable characters.")
    return items


def font(size):
    for path in FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


class Canvas:
    """Draws in 1920x1080 logical units onto a supersampled RGBA image."""

    def __init__(self, scale=SS, size=(W, H)):
        self.k = scale
        self.img = Image.new("RGBA", (size[0] * scale, size[1] * scale), (0, 0, 0, 0))
        self.d = ImageDraw.Draw(self.img)

    def p(self, *values):
        return [round(v * self.k) for v in values]

    def ellipse(self, cx, cy, rx, ry, fill, outline=None, width=0):
        self.d.ellipse(self.p(cx - rx, cy - ry, cx + rx, cy + ry), fill=fill, outline=outline,
                       width=round(width * self.k))

    def arc(self, cx, cy, rx, ry, start, end, fill, width):
        self.d.arc(self.p(cx - rx, cy - ry, cx + rx, cy + ry), start, end, fill=fill, width=round(width * self.k))

    def polygon(self, points, fill):
        self.d.polygon([tuple(self.p(x, y)) for x, y in points], fill=fill)

    def line(self, points, fill, width):
        self.d.line([tuple(self.p(x, y)) for x, y in points], fill=fill, width=round(width * self.k), joint="curve")

    def rounded(self, box, radius, fill, outline=None, width=0):
        self.d.rounded_rectangle(self.p(*box), radius=round(radius * self.k), fill=fill, outline=outline,
                                 width=round(width * self.k))

    def text(self, x, y, value, size, fill, anchor="mm"):
        self.d.text(tuple(self.p(x, y)), value, font=font(round(size * self.k)), fill=fill, anchor=anchor)

    def layer(self):
        return Canvas(self.k, (self.img.width // self.k, self.img.height // self.k))

    def paste(self, other, blur=0):
        top = other.img.filter(ImageFilter.GaussianBlur(blur * self.k)) if blur else other.img
        self.img.alpha_composite(top)

    def final(self, size):
        return self.img.resize(size, Image.LANCZOS)


def sky(c, rng, stars=90):
    column = Image.new("RGBA", (1, c.img.height))
    for y in range(c.img.height):
        t = y / (c.img.height - 1)
        column.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(SKY_TOP, SKY_BOTTOM)) + (255,))
    c.img.alpha_composite(column.resize(c.img.size))
    for _ in range(stars):
        x, y, r = rng.uniform(0, W), rng.uniform(0, H * 0.55), rng.uniform(1.2, 3.2)
        c.ellipse(x, y, r, r, (255, 248, 220, rng.randint(150, 255)))
    halo = c.layer()
    halo.ellipse(1640, 190, 120, 120, (255, 240, 190, 90))
    c.paste(halo, blur=40)
    c.ellipse(1640, 190, 78, 78, (255, 244, 200, 255))
    c.ellipse(1612, 172, 12, 10, (240, 226, 178, 255))
    c.ellipse(1664, 214, 8, 7, (240, 226, 178, 255))


def meadow(c, rng, path=False):
    c.ellipse(500, 1080, 1100, 360, HILL_BACK + (255,))
    c.ellipse(1600, 1110, 1000, 330, HILL_BACK + (255,))
    c.ellipse(960, 1260, 1500, 420, HILL_FRONT + (255,))
    if path:
        c.polygon([(700, 1080), (1050, 1080), (1000, 930), (1120, 860), (1060, 840), (900, 920)],
                  (150, 120, 92, 255))
    for _ in range(140):
        x, y = rng.uniform(0, W), rng.uniform(880, H)
        h = rng.uniform(14, 34)
        c.polygon([(x - 5, y), (x + 5, y), (x + rng.uniform(-6, 6), y - h)], (58, 132, 84, 255))


def pumpkin(c, cx, cy, k):
    c.ellipse(cx, cy + 6 * k, 118 * k, 84 * k, (0, 0, 0, 60))
    for dx, rx in ((-58, 60), (58, 60), (-28, 66), (28, 66), (0, 62)):
        c.ellipse(cx + dx * k, cy, rx * k, 80 * k, PUMPKIN + (255,), outline=PUMPKIN_RIDGE + (255,), width=4 * k)
    c.rounded((cx - 10 * k, cy - 104 * k, cx + 10 * k, cy - 70 * k), 6 * k, STEM + (255,))
    c.arc(cx + 30 * k, cy - 92 * k, 22 * k, 14 * k, 180, 360, STEM + (255,), 6 * k)
    # Happy closed eyes and a soft smile: friendly, never carved or toothy.
    for dx in (-34, 34):
        c.arc(cx + dx * k, cy - 8 * k, 16 * k, 12 * k, 200, 340, FACE + (255,), 7 * k)
        c.ellipse(cx + dx * 1.5 * k, cy + 18 * k, 13 * k, 8 * k, CHEEK + (200,))
    c.arc(cx, cy + 10 * k, 30 * k, 24 * k, 20, 160, FACE + (255,), 7 * k)


def bat(c, cx, cy, k, flap=0):
    wing = (74, 52, 120, 255)
    for side in (-1, 1):
        tip = cy - (30 + flap) * k
        c.polygon([(cx, cy - 6 * k), (cx + side * 64 * k, tip), (cx + side * 110 * k, cy - 10 * k),
                   (cx + side * 84 * k, cy + 2 * k), (cx + side * 62 * k, cy + 14 * k),
                   (cx + side * 38 * k, cy + 4 * k), (cx + side * 18 * k, cy + 14 * k)], wing)
    c.ellipse(cx, cy, 30 * k, 26 * k, (92, 66, 146, 255))
    for side in (-1, 1):
        c.polygon([(cx + side * 10 * k, cy - 20 * k), (cx + side * 24 * k, cy - 44 * k),
                   (cx + side * 26 * k, cy - 16 * k)], (92, 66, 146, 255))
        c.ellipse(cx + side * 11 * k, cy - 4 * k, 9 * k, 9 * k, (255, 255, 255, 255))
        c.ellipse(cx + side * 11 * k, cy - 3 * k, 4.5 * k, 4.5 * k, (40, 30, 60, 255))
        c.ellipse(cx + side * 19 * k, cy + 8 * k, 5 * k, 3 * k, CHEEK + (190,))
    c.arc(cx, cy + 5 * k, 9 * k, 7 * k, 20, 160, (255, 230, 240, 255), 3 * k)


def firefly(c, cx, cy, k, who, wave=False):
    """Cute beetle host. Flicker: pumpkin antenna tips. Glow: witch hat and striped scarf."""
    wings = c.layer()
    for side in (-1, 1):
        wings.ellipse(cx + side * 70 * k, cy - 40 * k, 62 * k, 96 * k, (220, 236, 255, 120),
                      outline=(255, 255, 255, 170), width=3 * k)
    c.paste(wings)
    c.ellipse(cx, cy + 92 * k, 58 * k, 70 * k, LIGHT + (255,))          # glowing abdomen (lantern)
    c.ellipse(cx, cy + 100 * k, 34 * k, 42 * k, LIGHT_CORE + (255,))
    c.ellipse(cx, cy + 10 * k, 64 * k, 54 * k, (120, 70, 52, 255))      # body
    c.ellipse(cx, cy - 8 * k, 56 * k, 26 * k, (232, 120, 72, 255))      # orange shield, like real fireflies
    for side in (-1, 1):
        c.line([(cx + side * 40 * k, cy + 40 * k), (cx + side * 78 * k, cy + 76 * k)], (70, 44, 36, 255), 7 * k)
    if wave:
        c.line([(cx + 52 * k, cy), (cx + 110 * k, cy - 60 * k)], (70, 44, 36, 255), 8 * k)
        c.ellipse(cx + 112 * k, cy - 64 * k, 10 * k, 10 * k, (70, 44, 36, 255))
    hx, hy = cx, cy - 78 * k
    for side in (-1, 1):
        tip = (hx + side * 64 * k, hy - 104 * k)
        c.line([(hx + side * 16 * k, hy - 40 * k), (hx + side * 40 * k, hy - 92 * k), tip], (70, 44, 36, 255), 6 * k)
        if who == "Flicker":
            c.ellipse(tip[0], tip[1], 17 * k, 14 * k, PUMPKIN + (255,), outline=PUMPKIN_RIDGE + (255,), width=2 * k)
            c.rounded((tip[0] - 3 * k, tip[1] - 22 * k, tip[0] + 3 * k, tip[1] - 12 * k), 2 * k, STEM + (255,))
        else:
            c.ellipse(tip[0], tip[1], 11 * k, 11 * k, LIGHT + (255,))
    c.ellipse(hx, hy, 58 * k, 52 * k, (64, 46, 86, 255))                # head
    for side in (-1, 1):
        c.ellipse(hx + side * 22 * k, hy - 4 * k, 17 * k, 19 * k, (255, 255, 255, 255))
        c.ellipse(hx + side * 22 * k, hy, 9 * k, 11 * k, (30, 24, 44, 255))
        c.ellipse(hx + side * 19 * k, hy - 5 * k, 3.5 * k, 3.5 * k, (255, 255, 255, 255))
        c.ellipse(hx + side * 40 * k, hy + 20 * k, 9 * k, 6 * k, CHEEK + (200,))
    c.arc(hx, hy + 16 * k, 18 * k, 14 * k, 20, 160, (255, 220, 230, 255), 4 * k)
    if who == "Glow":
        stripe = [(150, 96, 220, 255), (255, 160, 60, 255)]
        for n in range(5):
            c.rounded((hx - 52 * k + n * 21 * k, hy + 40 * k, hx - 30 * k + n * 21 * k, hy + 62 * k), 6 * k, stripe[n % 2])
        c.ellipse(hx, hy - 48 * k, 74 * k, 14 * k, (92, 60, 160, 255))  # hat brim
        c.polygon([(hx - 40 * k, hy - 50 * k), (hx + 40 * k, hy - 50 * k), (hx + 18 * k, hy - 150 * k)],
                  (110, 72, 186, 255))
        c.rounded((hx - 38 * k, hy - 66 * k, hx + 37 * k, hy - 52 * k), 4 * k, (255, 196, 92, 255))
        star(c, hx + 4 * k, hy - 96 * k, 12 * k, (255, 236, 140, 255))


def star(c, cx, cy, r, fill):
    pts = []
    for n in range(10):
        a = -math.pi / 2 + n * math.pi / 5
        rr = r if n % 2 == 0 else r * 0.45
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    c.polygon(pts, fill)


def lantern_diagram(c):
    c.rounded((620, 150, 1820, 820), 40, (255, 250, 236, 235), outline=(255, 196, 92, 255), width=6)
    c.text(1220, 220, "Inside a firefly's light", 54, (80, 52, 120, 255))
    # luciferin drop
    c.ellipse(800, 450, 70, 78, (255, 214, 80, 255))
    c.polygon([(745, 410), (855, 410), (800, 330)], (255, 214, 80, 255))
    c.arc(800, 460, 26, 20, 20, 160, FACE + (255,), 5)
    c.text(800, 575, "luciferin", 38, (80, 52, 120, 255))
    c.text(930, 450, "+", 80, (80, 52, 120, 255))
    # oxygen bubbles
    for x, y, r in ((1050, 420, 46), (1110, 490, 34), (1020, 500, 26)):
        c.ellipse(x, y, r, r, (140, 200, 255, 255), outline=(90, 150, 230, 255), width=4)
    c.text(1060, 575, "oxygen", 38, (80, 52, 120, 255))
    # luciferase helper
    c.ellipse(1060, 700, 40, 40, (150, 96, 220, 255))
    c.ellipse(1047, 693, 6, 6, (255, 255, 255, 255)); c.ellipse(1073, 693, 6, 6, (255, 255, 255, 255))
    c.arc(1060, 708, 14, 10, 20, 160, (255, 255, 255, 255), 4)
    c.text(1240, 700, "helper: luciferase", 34, (80, 52, 120, 255), anchor="lm")
    # arrow -> cool light
    c.line([(1190, 460), (1380, 460)], (80, 52, 120, 255), 12)
    c.polygon([(1380, 430), (1430, 460), (1380, 490)], (80, 52, 120, 255))
    star(c, 1600, 450, 120, LIGHT + (255,))
    star(c, 1600, 450, 64, LIGHT_CORE + (255,))
    c.text(1600, 620, "cool light!", 44, (80, 52, 120, 255))


def layout(shot, speaker):
    """Hosts [(who, x, y, scale, wave)], pumpkins [(x, y, scale)], static bats, path flag."""
    framing, scene = shot["framing"], shot["scene"]
    listener = "Glow" if speaker == "Flicker" else "Flicker"
    if scene == "diagram":
        return [("Glow", 300, 690, 0.95, True)], [(500, 820, 0.5)], [], False
    if scene == "meadow":
        return ([("Flicker", 640, 700, 0.55, False), ("Glow", 820, 680, 0.65, False)],
                [(1500, 800, 0.6), (230, 810, 0.55)], [(1300, 160, 0.6)], True)
    if scene == "finale":
        return ([("Flicker", 720, 600, 1.1, True), ("Glow", 1200, 570, 1.3, True)],
                [(250, 780, 0.85), (1670, 790, 0.85), (1450, 830, 0.5)],
                [(420, 220, 0.8), (1260, 140, 0.6)], False)
    if framing == "wide":
        return ([("Flicker", 760, 600, 1.0, False), ("Glow", 1200, 560, 1.25, False)],
                [(250, 780, 0.8), (1680, 790, 0.75), (1480, 830, 0.5)], [(380, 220, 0.8)], False)
    if framing == "medium":
        return ([("Flicker", 680, 660, 1.5, speaker == "Flicker"), ("Glow", 1270, 620, 1.75, speaker == "Glow")],
                [(170, 800, 0.8), (1760, 810, 0.75)], [(980, 150, 0.6)], False)
    who = speaker if framing == "close" else listener
    return [(who, 960, 540, 2.0, False)], [(300, 780, 1.0), (1640, 790, 0.85)], [(1400, 140, 0.7)], False


def glow_points(hosts, scene, rng):
    points = [(x, y + 96 * k, 100 * k) for _, x, y, k, _ in hosts]
    if scene == "diagram":
        points.append((1600, 450, 130))
    if scene == "meadow":
        for gx, gy in ((420, 380), (900, 300), (1380, 420), (1600, 640), (300, 640), (1100, 600)):
            for n in range(5):
                points.append((gx + rng.uniform(-90, 90), gy + rng.uniform(-60, 60), 18))
    else:
        for _ in range(10):
            points.append((rng.uniform(80, W - 80), rng.uniform(300, 820), 26))
    return points


def render_shot(shot, index, speaker):
    """Returns (still RGB 1920x1080, glow RGBA 480x270). Same shot, index and speaker -> same bytes.

    The PRNG is seeded from a fixed string (Python seeds str via SHA-512), so stars and grass are
    reproducible across runs and machines with the same Pillow build."""
    require_pillow()
    rng = random.Random(f"kidscast-frames-v1:{index}:{shot['framing']}:{shot['scene']}")
    hosts, pumpkins, bats, path = layout(shot, speaker)
    lights = glow_points(hosts, shot["scene"], rng)
    c = Canvas()
    sky(c, rng)
    meadow(c, rng, path=path)
    for x, y, k in bats:
        bat(c, x, y, k)
    for x, y, k in pumpkins:
        pumpkin(c, x, y, k)
    if shot["scene"] == "diagram":
        lantern_diagram(c)
    for who, x, y, k, wave in hosts:
        firefly(c, x, y, k, who, wave)
    if shot["scene"] == "meadow":
        for x, y, r in lights[len(hosts):]:
            c.ellipse(x, y, 7, 7, LIGHT_CORE + (255,))
    if shot["scene"] == "finale":
        c.rounded((560, 70, 1360, 170), 50, (255, 196, 92, 240))
        c.text(960, 120, "Tiny glowing beetles!", 56, (80, 40, 110, 255))
    still = c.final((W, H)).convert("RGB")
    g = Canvas(scale=1, size=(W // GLOW_DIV, H // GLOW_DIV))
    for x, y, r in lights:
        g.ellipse(x / GLOW_DIV, y / GLOW_DIV, r / GLOW_DIV, r / GLOW_DIV, LIGHT + (105,))
        g.ellipse(x / GLOW_DIV, y / GLOW_DIV, r / GLOW_DIV / 2.5, r / GLOW_DIV / 2.5, LIGHT_CORE + (200,))
    glow = g.img.filter(ImageFilter.GaussianBlur(4))
    return still, glow


def render_bat_sprite():
    require_pillow()
    c = Canvas(size=(240, 150))
    bat(c, 120, 80, 1.0, flap=8)
    return c.final((240, 150))


def wrap(text, fnt, width):
    lines, current = [], ""
    for word in text.split():
        trial = (current + " " + word).strip()
        if fnt.getlength(trial) <= width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
    return lines + [current] if current else lines


def render_caption(speaker, text):
    """Caption strip, 1280x200 RGBA, overlaid at the bottom. Burned in because this ffmpeg has no
    drawtext/libass; the same cue also goes into the mov_text track and episode.srt."""
    require_pillow()
    size = 30
    while True:
        lines = wrap(text, font(size * SS), 1080 * SS)
        if len(lines) <= 3 or size <= 20:
            break
        size -= 2
    c = Canvas(size=(OUT_W, CAPTION_H))
    line_h = size * 1.3
    top = CAPTION_H - 12 - (52 + line_h * len(lines))
    c.rounded((70, top, OUT_W - 70, CAPTION_H - 12), 22, (24, 18, 48, 215))
    c.rounded((96, top - 18, 126 + font(26).getlength(speaker), top + 22), 18, SPEAKER_COLORS[speaker] + (255,))
    c.text(111, top + 2, speaker, 26, (40, 26, 60, 255), anchor="lm")
    for n, value in enumerate(lines):
        c.text(100, top + 42 + n * line_h, value, size, (255, 255, 255, 255), anchor="lm")
    return c.final((OUT_W, CAPTION_H))


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def render_frames(root, episode_id, shots_file=SHOTS):
    """Writes shots.json and frames/ into the private dir; invalidates approval and stale video."""
    require_pillow()
    path = cli.episode_path(root, episode_id)
    cli.check_regular(path / "script.json")
    script = json.loads((path / "script.json").read_text())
    cli.validate_script(script)
    shots_file = Path(shots_file)
    if shots_file.stat().st_size > 100000:
        raise ValueError("Shot list exceeds 100 KB limit.")
    shots = json.loads(shots_file.read_text())
    items = validate_shots(shots, script)
    cli.invalidate_video(root, episode_id)
    frames = path / "frames"
    if frames.is_symlink():
        raise ValueError("Unsafe frames directory.")
    frames.mkdir(mode=0o700, exist_ok=True)
    listing = []
    for n, shot in enumerate(items):
        line = script["lines"][n]
        still, glow = render_shot(shot, n, line["speaker"])
        for kind, image in (("shot", still), ("glow", glow), ("caption", render_caption(line["speaker"], line["text"]))):
            target = frames / f"{kind}-{n:02}.png"
            if target.is_symlink():
                raise ValueError("Unsafe frame path.")
            image.save(target, format="PNG", optimize=False)
            listing.append({"file": f"frames/{target.name}", "sha256": sha256(target)})
    bat_file = frames / "bat.png"
    if bat_file.is_symlink():
        raise ValueError("Unsafe frame path.")
    render_bat_sprite().save(bat_file, format="PNG", optimize=False)
    listing.append({"file": "frames/bat.png", "sha256": sha256(bat_file)})
    cli.write_json(path / "shots.json", shots)
    cli.write_json(path / "frames.json", {"renderer": "kidscast-frames-v1 (Pillow, deterministic)",
                                          "still_size": [W, H], "files": listing})
    cli.write_json(path / "state.json", {"status": "frames-ready", "at": cli.stamp()})
    return listing
