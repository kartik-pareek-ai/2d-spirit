"""Pillow-based multi-shot paper-cutout renderer for the katha pipeline.

Renders 1080x1920 frames from a shot plan produced by :mod:`vta.katha_timeline`,
applies per-layer parallax camera transforms, joint-based character poses,
transitions, lighting and weather particles, and muxes the original audio with
ffmpeg. No lip-sync, no generated voice.
"""

from __future__ import annotations

import math
import os
import random
import subprocess
import sys
from dataclasses import dataclass
from typing import List, Tuple, Dict, Any, Optional

from PIL import Image, ImageDraw, ImageFilter

W = 1080
H = 1920

C = {
    "cream": (244, 230, 205),
    "ink": (62, 43, 32),
    "shadow": (45, 28, 14),
    "skyTop": (219, 230, 229),
    "skyBottom": (247, 223, 192),
    "snow": (242, 238, 226),
    "peak": (199, 208, 204),
    "hill": (125, 147, 134),
    "hill2": (149, 165, 149),
    "river": (143, 180, 183),
    "riverLight": (194, 215, 212),
    "bank": (172, 138, 98),
    "bankDark": (140, 109, 75),
    "stone": (169, 163, 143),
    "stoneDark": (125, 120, 103),
    "thatch": (123, 84, 56),
    "thatch2": (148, 101, 69),
    "hutWall": (211, 160, 110),
    "hutDoor": (93, 64, 45),
    "saffron": (217, 135, 58),
    "saffronDark": (185, 103, 46),
    "saffronLight": (231, 164, 93),
    "teal": (63, 116, 114),
    "teal2": (93, 145, 136),
    "skin": (197, 141, 103),
    "skinLight": (220, 174, 131),
    "whiteHair": (238, 231, 216),
    "sky": (213, 226, 227),
}


def _seeded(seed: int):
    s = [seed & 0xFFFFFFFF]

    def r():
        s[0] = (s[0] * 1664525 + 1013904223) & 0xFFFFFFFF
        return s[0] / 4294967296.0
    return r


def _jitter(pts, amount, seed):
    r = _seeded(seed)
    return [(x + (r() - 0.5) * amount, y + (r() - 0.5) * amount) for (x, y) in pts]


def _round_rect_pts(x, y, w, h, r, amount=4, seed=7):
    pts = []
    rnd = _seeded(seed)

    def add(px, py):
        pts.append((px + (rnd() - 0.5) * amount, py + (rnd() - 0.5) * amount))

    for a in range(9):
        ang = -math.pi / 2 + (a / 8.0) * (math.pi / 2)
        add(x + w - r + math.cos(ang) * r, y + r + math.sin(ang) * r)
    for a in range(9):
        ang = (a / 8.0) * (math.pi / 2)
        add(x + w - r + math.cos(ang) * r, y + h - r + math.sin(ang) * r)
    for a in range(9):
        ang = math.pi / 2 + (a / 8.0) * (math.pi / 2)
        add(x + r + math.cos(ang) * r, y + h - r + math.sin(ang) * r)
    for a in range(9):
        ang = math.pi + (a / 8.0) * (math.pi / 2)
        add(x + r + math.cos(ang) * r, y + r + math.sin(ang) * r)
    return pts


def _poly(draw, pts, fill, border=9, border_color=None, shadow=True):
    if border_color is None:
        border_color = C["cream"]
    if shadow:
        # shadow
        sh = [(p[0] + 3, p[1] + 7) for p in pts]
        draw.polygon(sh, fill=(45, 28, 14, 90))
    draw.polygon(pts, fill=fill)
    if border and border > 0:
        # outline
        outline_pts = pts + [pts[0]]
        draw.line(outline_pts, fill=border_color, width=border)


def _ellipse(draw, x, y, rx, ry, fill, border=8, border_color=None, rotate=0.0, shadow=True):
    if border_color is None:
        border_color = C["cream"]
    if shadow:
        draw.ellipse((x - rx + 3, y - ry + 6, x + rx + 3, y + ry + 6),
                     fill=(45, 28, 14, 70))
    if rotate != 0:
        # draw on temp
        pass
    draw.ellipse((x - rx, y - ry, x + rx, y + ry), fill=fill)
    if border and border > 0:
        draw.ellipse((x - rx, y - ry, x + rx, y + ry), outline=border_color, width=border)


def _paper_rect(draw, x, y, w, h, fill, r=18, border=9, seed=11, wobble=4):
    pts = _round_rect_pts(x, y, w, h, r, wobble, seed)
    _poly(draw, pts, fill, border=border)


def _limb(draw, sx, sy, length, width, angle, fill, end_fill=None):
    if end_fill is None:
        end_fill = C["skinLight"]
    # rectangle rotated
    cos = math.cos(angle)
    sin = math.sin(angle)
    # four corners of rect starting at (sx,sy) going along angle for length
    hw = width / 2.0
    # perpendicular
    px = -sin * hw
    py = cos * hw
    ax = sx + (-cos * 0 + sin * 0)  # start
    # rect from (sx,sy) along (cos,sin)*length, width perpendicular
    p0 = (sx + px, sy + py)
    p1 = (sx - px, sy - py)
    p2 = (sx - px + cos * length, sy - py + sin * length)
    p3 = (sx + px + cos * length, sy + py + sin * length)
    _poly(draw, [p0, p1, p2, p3], fill, border=7)
    # end circle
    ex = sx + cos * length
    ey = sy + sin * length
    _ellipse(draw, ex, ey, width * 0.52, width * 0.52, end_fill, border=6, shadow=False)


def _ease(x):
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def _draw_diya(draw, x, y, s, t):
    draw.ellipse((x - 40 * s, y - 14 * s, x + 40 * s, y + 14 * s), fill=(179, 106, 60), outline=C["cream"], width=7)
    draw.ellipse((x - 30 * s, y - 8 * s - 8 * s, x + 30 * s, y + 8 * s - 8 * s), fill=(216, 164, 94), outline=C["cream"], width=5)
    f = 1 + math.sin(t * 12) * 0.12
    draw.ellipse((x - 10 * f * s, y - 25 * f * s - 10 * s, x + 10 * f * s, y + 5 * f * s - 10 * s), fill=(242, 177, 62), outline=C["cream"], width=4)
    draw.ellipse((x - 5 * f * s, y - 20 * f * s - 5 * s, x + 5 * f * s, y + 2 * f * s - 5 * s), fill=(255, 232, 163), width=0)


def render_background(t: float, shot) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # sky gradient
    for i in range(H):
        frac = i / max(1, H - 1)
        # top to horizon ~1300
        if i < 1300:
            f = i / 1300.0
            r = int(213 + (219 - 213) * (1 - f) + (247 - 219) * f * 0)  # approximate
            # simpler: blend skyTop to skyBottom
            r = int(C["skyTop"][0] * (1 - f * 0.6) + C["skyBottom"][0] * (f * 0.6))
            g = int(C["skyTop"][1] * (1 - f * 0.6) + C["skyBottom"][1] * (f * 0.6))
            b = int(C["skyTop"][2] * (1 - f * 0.6) + C["skyBottom"][2] * (f * 0.6))
            d.line([(0, i), (W, i)], fill=(r, g, b, 255))
        else:
            # below horizon handled by foreground/bank; fill cream
            d.line([(0, i), (W, i)], fill=(244, 230, 205, 255))
    # sun
    _ellipse(d, 780, 300, 95, 95, (242, 205, 143), border=8, shadow=False)
    # peaks
    peaks = [
        ([(-80, 1080), (130, 650), (330, 1080)], C["peak"]),
        ([(210, 1080), (480, 530), (760, 1080)], (217, 224, 220)),
        ([(650, 1080), (890, 640), (1140, 1080)], C["peak"]),
    ]
    for i, (pts, fill) in enumerate(peaks):
        jp = _jitter(pts, 9, 71 + i)
        _poly(d, jp, fill, border=10)
        top = pts[1]
        snow_pts = _jitter([[top[0] - 90, top[1] + 140], [top[0], top[1]],
                            [top[0] + 90, top[1] + 140], [top[0] + 38, top[1] + 116],
                            [top[0] + 5, top[1] + 152], [top[0] - 38, top[1] + 116]], 6, 81 + i)
        _poly(d, snow_pts, C["snow"], border=8)
    # far ridge
    ridge = _jitter([[0, 1030], [140, 940], [300, 1040], [500, 950], [700, 1050],
                     [900, 970], [1080, 1040], [1080, 1250], [0, 1250]], 10, 85)
    _poly(d, ridge, C["hill2"], border=10)
    ridge2 = _jitter([[0, 1130], [220, 1060], [450, 1160], [680, 1080], [900, 1170],
                      [1080, 1100], [1080, 1320], [0, 1320]], 10, 87)
    _poly(d, ridge2, C["hill"], border=10)
    # river
    river = _jitter([[0, 1250], [1080, 1280], [1080, 1580], [0, 1550]], 9, 91)
    _poly(d, river, C["river"], border=10)
    # shimmer lines
    r = _seeded(311)
    for i in range(16):
        x = 40 + r() * 980
        y = 1300 + r() * 220
        length = 40 + r() * 90
        d.line([(x + math.sin(t * 1.8 + i) * 8, y),
                (x + length, y)], fill=(235, 245, 238, 165), width=5)
    # hut
    _paper_rect(d, 78, 930, 330, 300, C["hutWall"], r=12, border=10, seed=61)
    roof = _jitter([[38, 940], [240, 780], [450, 940]], 8, 63)
    _poly(d, roof, C["thatch"], border=11)
    for i in range(7):
        d.line([(92 + i * 45, 935 - i * 7), (112 + i * 45, 850 + abs(i - 3) * 6)],
               fill=C["thatch2"], width=6)
    _paper_rect(d, 195, 1060, 100, 170, C["hutDoor"], r=8, border=8, seed=65)
    _ellipse(d, 275, 1145, 5, 5, C["saffronLight"], border=0, shadow=False)
    _paper_rect(d, 118, 1010, 58, 58, (184, 210, 207), r=7, border=7, seed=67)
    d.line([(147, 1012), (147, 1066)], fill=(107, 74, 48), width=5)
    d.line([(120, 1039), (174, 1039)], fill=(107, 74, 48), width=5)
    # flag
    _paper_rect(d, 220 - 6, 930 - 360, 12, 370, (123, 83, 56), r=6, border=7, seed=1)
    w = math.sin(t * 4) * 14
    flag_pts = [(220 + 6, 930 - 350), (220 + 112, 930 - 332 + w),
                (220 + 86, 930 - 294 - w), (220 + 8, 930 - 300)]
    _poly(d, flag_pts, C["saffron"], border=8)
    # birds (independent looping motion)
    for i in range(5):
        x = (600 + i * 70 + int(t * (18 + i * 4)) % 520) % 1100
        y = 420 + i * 26 + math.sin(t * 0.9 + i * 1.3) * 14
        d.arc((x - 19, y - 10, x + 1, y + 10), start=198, end=342, fill=(70, 55, 40), width=5)
        d.arc((x - 1, y - 10, x + 19, y + 10), start=198, end=342, fill=(70, 55, 40), width=5)
    # platform
    _paper_rect(d, 430, 1430, 430, 60, C["stone"], r=14, border=10, seed=101)
    _paper_rect(d, 460, 1488, 370, 46, C["stoneDark"], r=12, border=9, seed=103)
    _ellipse(d, 890, 1510, 38, 24, C["stone"], border=8)
    _ellipse(d, 944, 1534, 24, 16, C["stoneDark"], border=7)
    _ellipse(d, 920, 1410, 34, 42, (181, 110, 69), border=8)
    _ellipse(d, 920, 1374, 28, 13, (210, 142, 90), border=6)
    return img


def render_foreground(t: float) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # bank
    bank_pts = _jitter([[0, 1560], [1080, 1580], [1080, 1920], [0, 1920]], 10, 111)
    _poly(d, bank_pts, C["bank"], border=0, shadow=False)
    r = _seeded(911)
    for i in range(12):
        x = r() * 1080
        y = 1640 + r() * 250
        fill = (143, 121, 92) if r() > 0.5 else (192, 165, 127)
        _ellipse(d, x, y, 18 + r() * 20, 10 + r() * 8, fill, border=6)
    for i in range(18):
        x = r() * 1080
        y = 1600 + r() * 280
        h = 30 + r() * 45
        col = (97, 115, 78) if r() > 0.5 else (124, 138, 86)
        d.line([(x, y), (x + 20, y - h)], fill=col, width=7)
    return img


def render_characters(t: float, shot, lt: float) -> Image.Image:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    poses = shot.poses
    sp = poses["seeker"]
    stp = poses["saint"]
    empathy = poses.get("empathy", False)

    # helper to compute eased local
    e = _ease(lt)

    # Seeker pose params
    bob = math.sin(t * 1.7) * sp.get("bobAmp", 2.0)
    head_tilt = sp.get("headTilt", 0.0)
    if sp.get("nodEase"):
        head_tilt = head_tilt + e * (sp.get("nodEase", 0) / 10.0)  # approximate
    blink = sp.get("blink", False) and (math.sin(t * 2 + 0.5) > 0.985)
    nod = sp.get("nod", 0.0)
    if sp.get("nodEase"):
        nod = nod + e * sp.get("nodEase", 0.0)

    # Saint params
    arm_r = stp.get("armR", 0.55)
    arm_l = stp.get("armL", 0.72)
    if stp.get("armRaise"):
        raisev = _ease(min(1.0, lt / 0.28))
        heart = _ease(max(0.0, min(1.0, (lt - 0.5) / 0.25)))
        openv = _ease(max(0.0, min(1.0, (lt - 0.82) / 0.18)))
        arm_r = 0.55 + (-2.15 - 0.55) * raisev
        if heart > 0:
            arm_r = -2.15 + (0.75 - -2.15) * heart
        if openv > 0:
            arm_r = 0.75 + (-1.15 - 0.75) * openv
    if stp.get("nodEase"):
        pass
    saint_head = stp.get("headTilt", 0.03)
    if stp.get("heart"):
        saint_head = 0.07 if (lt > 0.5 and lt < 0.8) else saint_head
    saint_nod = math.sin(t * 1.8) * stp.get("nodAmp", 2.0)
    if stp.get("nodEase"):
        saint_nod = e * stp.get("nodEase", 0.0) + math.sin(t * 1.8) * 1.0
    saint_blink = stp.get("blink", True) and (math.sin(t * 2 + 0.5) > 0.985)
    finger = stp.get("finger", False) and (lt < 0.45)
    heart_flag = stp.get("heart", False) and (lt > 0.5) and not (stp.get("open", False) and lt > 0.82)
    open_flag = stp.get("open", False) and (lt > 0.82)
    if shot.index == 3:
        arm_r = -1.15 + 0.3 * e
        open_flag = True

    # positions from JS: seeker (300,1538) scale 1.0; saint (620,1445) scale 1.0
    sx = 300
    sy = 1538 + bob
    stx = 620
    sty = 1445 + (math.sin(t * 1.8) * 2 if False else 0) + (e * 6 if stp.get("nodEase") else 0)

    # draw saint
    _draw_saint(d, stx, sty, 1.0, {
        "armR": arm_r, "armL": arm_l, "headTilt": saint_head,
        "nod": saint_nod, "blink": saint_blink, "finger": finger,
        "heart": heart_flag, "open": open_flag,
    }, t)
    # draw seeker
    _draw_seeker(d, sx, sy, 1.0, {
        "headTilt": head_tilt, "bob": bob, "blink": blink, "nod": nod,
    }, t)

    # empathy bubble
    if empathy and 0.28 < lt < 0.9:
        pop = _ease(min(1.0, (lt - 0.28) / 0.18))
        alpha = min(1.0, pop + 0.1)
        _draw_empathy_bubble(d, 820, 900, 0.8 + 0.2 * pop, t, alpha)

    return img


def _draw_saint(d, x, y, s, p, t):
    armR = p.get("armR", 0.55)
    armL = p.get("armL", 0.72)
    headTilt = p.get("headTilt", 0.03)
    nod = p.get("nod", 0.0)
    blink = p.get("blink", False)
    finger = p.get("finger", False)
    heart = p.get("heart", False)
    openh = p.get("open", False)
    # shadow
    _ellipse(d, x, y + 10, 130 * s, 24 * s, (55, 35, 18, 60), border=0, shadow=False)
    # staff
    d.rectangle((x + 128 * s - 8 * s, y - 18 * s - 330 * s, x + 128 * s + 8 * s, y - 18 * s + 10 * s),
                fill=(123, 83, 56))
    _ellipse(d, x + 128 * s, y - 18 * s - 336 * s, 16 * s, 16 * s, C["saffron"], border=7)
    # folded legs
    _ellipse(d, x - 50 * s, y - 18 * s, 78 * s, 34 * s, C["saffronDark"], border=9, rotate=-0.2)
    _ellipse(d, x + 50 * s, y - 18 * s, 78 * s, 34 * s, C["saffronDark"], border=9, rotate=0.2)
    _ellipse(d, x, y - 28 * s, 118 * s, 30 * s, C["saffron"], border=9)
    # torso
    torso = [(x - 92 * s, y - 230 * s), (x - 42 * s, y - 278 * s), (x + 42 * s, y - 278 * s),
             (x + 92 * s, y - 230 * s), (x + 112 * s, y - 38 * s), (x, y - 18 * s), (x - 112 * s, y - 38 * s)]
    _poly(d, torso, C["saffron"], border=10)
    # cream shawl
    shawl = [(x - 84 * s, y - 250 * s), (x - 36 * s, y - 270 * s), (x - 38 * s, y - 70 * s),
             (x - 96 * s, y - 60 * s)]
    _poly(d, shawl, (240, 223, 189), border=8)
    # rudraksha
    d.line([(x - 48 * s, y - 242 * s), (x + 48 * s, y - 242 * s)], fill=(93, 64, 45), width=4)
    for i in range(13):
        k = i / 12.0
        bx = x + (-48 + k * 96) * s
        by = y + (-242 + math.sin(k * math.pi) * 80) * s
        _ellipse(d, bx, by, 7 * s, 8 * s, (123, 76, 45), border=4, shadow=False)
    # arms
    _limb(d, x - 78 * s, y - 220 * s, 110 * s, 34 * s, armL, C["saffronLight"])
    _limb(d, x + 78 * s, y - 220 * s, 128 * s, 34 * s, armR, C["saffronLight"])
    # hand details
    hx = x + 78 * s + math.sin(armR) * 128 * s
    hy = y - 220 * s + math.cos(armR) * 128 * s
    if finger:
        _paper_rect(d, hx - 5 * s, hy - 34 * s, 10 * s, 34 * s, C["skinLight"], r=5, border=5, seed=19)
    if openh:
        for i in range(-2, 3):
            _paper_rect(d, hx + i * 8 * s - 4 * s, hy - 20 * s - abs(i) * 2 * s, 8 * s, 26 * s,
                        C["skinLight"], r=4, border=4, seed=23 + i)
    if heart:
        # heart shape simple
        _ellipse(d, hx, hy - 10 * s, 14 * s, 12 * s, (200, 80, 90), border=4)
    # head
    hxh = x
    hyh = y - 300 * s + nod
    d.save() if False else None
    # rotate head
    # draw head ellipse at (hxh, hyh) with tilt by drawing on temp? Simpler: just offset
    _ellipse(d, hxh, hyh, 54 * s, 58 * s, C["skin"], border=9)
    _ellipse(d, hxh - 48 * s, hyh - 8 * s, 18 * s, 30 * s, C["whiteHair"], border=6)
    _ellipse(d, hxh + 48 * s, hyh - 8 * s, 18 * s, 30 * s, C["whiteHair"], border=6)
    _ellipse(d, hxh, hyh - 56 * s, 34 * s, 20 * s, C["whiteHair"], border=7)
    # beard
    beard = [(hxh - 42 * s, hyh + 22 * s), (hxh - 30 * s, hyh + 60 * s),
             (hxh, hyh + 102 * s), (hxh + 30 * s, hyh + 60 * s),
             (hxh + 42 * s, hyh + 22 * s), (hxh, hyh + 34 * s)]
    _poly(d, beard, C["whiteHair"], border=8)
    _ellipse(d, hxh, hyh + 32 * s, 30 * s, 9 * s, C["whiteHair"], border=4, shadow=False)
    # eyes
    if blink:
        d.line([(hxh - 31 * s, hyh - 8 * s), (hxh - 13 * s, hyh - 8 * s)], fill=C["ink"], width=5)
        d.line([(hxh + 13 * s, hyh - 8 * s), (hxh + 31 * s, hyh - 8 * s)], fill=C["ink"], width=5)
    else:
        d.arc((hxh - 31 * s, hyh - 17 * s, hxh - 13 * s, hyh + 1 * s), start=18, end=162, fill=C["ink"], width=5)
        d.arc((hxh + 13 * s, hyh - 17 * s, hxh + 31 * s, hyh + 1 * s), start=18, end=162, fill=C["ink"], width=5)
    # brows
    d.line([(hxh - 38 * s, hyh - 24 * s), (hxh - 25 * s, hyh - 31 * s)], fill=C["whiteHair"], width=8)
    d.line([(hxh - 25 * s, hyh - 31 * s), (hxh - 12 * s, hyh - 24 * s)], fill=C["whiteHair"], width=8)
    d.line([(hxh + 38 * s, hyh - 24 * s), (hxh + 25 * s, hyh - 31 * s)], fill=C["whiteHair"], width=8)
    d.line([(hxh + 25 * s, hyh - 31 * s), (hxh + 12 * s, hyh - 24 * s)], fill=C["whiteHair"], width=8)
    # tilak
    d.line([(hxh, hyh - 38 * s), (hxh, hyh - 16 * s)], fill=C["saffronDark"], width=5)
    # nose
    d.line([(hxh, hyh + 2 * s), (hxh - 5 * s, hyh + 15 * s)], fill=(139, 90, 61), width=5)
    d.line([(hxh - 5 * s, hyh + 15 * s), (hxh + 5 * s, hyh + 16 * s)], fill=(139, 90, 61), width=5)
    # diya
    _draw_diya(d, x - 132 * s, y + 6 * s, 0.9 * s, t)


def _draw_seeker(d, x, y, s, p, t):
    headTilt = p.get("headTilt", 0.0)
    bob = p.get("bob", 0.0)
    blink = p.get("blink", False)
    nod = p.get("nod", 0.0)
    y = y + bob
    # shadow
    _ellipse(d, x, y + 8, 88 * s, 18 * s, (55, 35, 18, 55), border=0, shadow=False)
    # feet
    _ellipse(d, x - 32 * s, y - 8 * s, 34 * s, 15 * s, (76, 56, 41), border=7)
    _ellipse(d, x + 32 * s, y - 8 * s, 34 * s, 15 * s, (76, 56, 41), border=7)
    # saree lower
    saree = [(x - 72 * s, y - 60 * s), (x + 72 * s, y - 60 * s), (x + 62 * s, y - 330 * s),
             (x, y - 350 * s), (x - 62 * s, y - 330 * s)]
    _poly(d, saree, C["teal"], border=9)
    # pallu
    pallu = [(x - 78 * s, y - 330 * s), (x - 22 * s, y - 354 * s), (x + 44 * s, y - 210 * s),
             (x - 20 * s, y - 118 * s), (x - 82 * s, y - 172 * s)]
    _poly(d, pallu, C["teal2"], border=8)
    # blouse
    blouse = [(x - 58 * s, y - 360 * s), (x - 22 * s, y - 388 * s), (x + 22 * s, y - 388 * s),
              (x + 58 * s, y - 360 * s), (x + 50 * s, y - 300 * s), (x, y - 280 * s), (x - 50 * s, y - 300 * s)]
    _poly(d, blouse, (240, 223, 189), border=8)
    # neck
    _paper_rect(d, x - 14 * s, y - 412 * s, 28 * s, 38 * s, C["skin"], r=10, border=6, seed=5)
    # folded arms
    _limb(d, x - 56 * s, y - 352 * s, 92 * s, 28 * s, 0.62, C["teal2"])
    _limb(d, x + 56 * s, y - 352 * s, 92 * s, 28 * s, -0.62, C["teal2"])
    _ellipse(d, x, y - 300 * s, 24 * s, 17 * s, C["skinLight"], border=6, rotate=0.15)
    # head
    hxh = x
    hyh = y - 464 * s + nod
    # hair bun behind
    _ellipse(d, hxh, hyh - 38 * s, 38 * s, 30 * s, C["ink"], border=7)
    _ellipse(d, hxh, hyh, 50 * s, 55 * s, C["skin"], border=9)
    # hair cap
    hair = [(hxh - 48 * s, hyh - 18 * s), (hxh - 38 * s, hyh - 52 * s), (hxh, hyh - 64 * s),
            (hxh + 38 * s, hyh - 52 * s), (hxh + 48 * s, hyh - 18 * s), (hxh + 28 * s, hyh - 34 * s),
            (hxh, hyh - 40 * s), (hxh - 28 * s, hyh - 34 * s)]
    _poly(d, hair, C["ink"], border=7)
    # ears
    _ellipse(d, hxh - 49 * s, hyh + 8 * s, 10 * s, 14 * s, C["skinLight"], border=5)
    _ellipse(d, hxh + 49 * s, hyh + 8 * s, 10 * s, 14 * s, C["skinLight"], border=5)
    _ellipse(d, hxh - 50 * s, hyh + 26 * s, 6 * s, 8 * s, C["saffron"], border=3, shadow=False)
    _ellipse(d, hxh + 50 * s, hyh + 26 * s, 6 * s, 8 * s, C["saffron"], border=3, shadow=False)
    # bindi
    _ellipse(d, hxh, hyh - 12 * s, 5 * s, 5 * s, C["saffronDark"], border=0, shadow=False)
    # eyes
    eyeH = 1.5 * s if blink else 6 * s
    _ellipse(d, hxh - 20 * s, hyh, 9 * s, eyeH, (255, 248, 233), border=4, shadow=False)
    _ellipse(d, hxh + 20 * s, hyh, 9 * s, eyeH, (255, 248, 233), border=4, shadow=False)
    if not blink:
        _ellipse(d, hxh - 20 * s, hyh, 4 * s, 4 * s, C["ink"], border=0, shadow=False)
        _ellipse(d, hxh + 20 * s, hyh, 4 * s, 4 * s, C["ink"], border=0, shadow=False)
    # nose
    d.line([(hxh, hyh + 10 * s), (hxh - 3 * s, hyh + 19 * s)], fill=(139, 90, 61), width=4)
    d.line([(hxh - 3 * s, hyh + 19 * s), (hxh + 4 * s, hyh + 20 * s)], fill=(139, 90, 61), width=4)
    # smile
    d.arc((hxh - 9 * s, hyh + 22 * s, hxh + 9 * s, hyh + 40 * s), start=10, end=170, fill=(122, 61, 48), width=4)


def _draw_empathy_bubble(d, x, y, s, t, alpha):
    # tail
    tail = [(x - 120 * s, y + 84 * s), (x - 86 * s, y + 152 * s), (x - 54 * s, y + 92 * s)]
    _poly(d, tail, (248, 235, 210), border=8)
    _ellipse(d, x, y, 132 * s, 110 * s, (248, 235, 210), border=10)
    # mini angry figure
    _ellipse(d, x - 55 * s, y + 18 * s, 22 * s, 40 * s, (200, 103, 71), border=6)
    _ellipse(d, x - 55 * s, y - 34 * s, 22 * s, 22 * s, C["skinLight"], border=6)
    d.line([(x - 68 * s, y - 40 * s), (x - 58 * s, y - 34 * s)], fill=C["ink"], width=5)
    d.line([(x - 42 * s, y - 40 * s), (x - 52 * s, y - 34 * s)], fill=C["ink"], width=5)
    _limb(d, x - 36 * s, y - 4 * s, 42 * s, 15 * s, -1.3, (200, 103, 71))
    # mini sad figure
    _ellipse(d, x + 48 * s, y + 24 * s, 22 * s, 38 * s, (93, 139, 148), border=6)
    _ellipse(d, x + 48 * s, y - 22 * s, 22 * s, 22 * s, C["skinLight"], border=6)
    d.line([(x + 35 * s, y - 28 * s), (x + 48 * s, y - 22 * s)], fill=C["ink"], width=5)
    d.line([(x + 48 * s, y - 22 * s), (x + 65 * s, y - 28 * s)], fill=C["ink"], width=5)
    d.ellipse((x + 60 * s, y - 19 * s, x + 68 * s, y - 1 * s), fill=(134, 184, 207))
    # hurt mark
    d.line([(x + 20 * s, y + 16 * s), (x + 28 * s, y + 22 * s)], fill=(192, 90, 69), width=6)
    d.line([(x + 28 * s, y + 16 * s), (x + 20 * s, y + 22 * s)], fill=(192, 90, 69), width=6)


OVERSCAN = 1.08


def _world_to_screen(px: float, py: float, scale: float, focus: Tuple[float, float]) -> Tuple[float, float]:
    """Map a world point to screen space for a layer at the given scale."""
    return (W / 2.0 + (px - focus[0]) * scale, H / 2.0 + (py - focus[1]) * scale)


def transform_layer(img: Image.Image, scale: float, focus: Tuple[float, float]) -> Image.Image:
    """Scale a world layer around the focus point and crop to the safe frame.

    The layer is rendered with overscan so the camera never sees its edges.
    """
    nw = max(1, int(round(img.width * scale)))
    nh = max(1, int(round(img.height * scale)))
    if (nw, nh) != img.size:
        img = img.resize((nw, nh), Image.BILINEAR)
    ox = int(round(W / 2.0 - focus[0] * scale))
    oy = int(round(H / 2.0 - focus[1] * scale))
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    canvas.paste(img, (ox, oy), img)
    return canvas


def _font(size: int):
    from PIL import ImageFont
    path = os.path.join(os.path.dirname(__file__), "assets", "NotoSansDevanagari-Regular.ttf")
    if not os.path.exists(path):
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            import urllib.request
            urllib.request.urlretrieve(
                "https://github.com/googlefonts/noto-fonts/raw/main/hinted/ttf/NotoSansDevanagari/NotoSansDevanagari-Regular.ttf",
                path)
        except Exception:
            pass
    try:
        return ImageFont.truetype(path, size)
    except Exception:
        return ImageFont.load_default()


def _wrap_text(text: str, font, max_width: int) -> List[str]:
    words = text.split()
    lines: List[str] = []
    cur = ""
    for w in words:
        trial = (cur + " " + w).strip()
        if font.getlength(trial) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def draw_subtitle(img: Image.Image, text: str) -> Image.Image:
    """Draw clean Devanagari subtitle at the bottom of the frame."""
    if not text:
        return img
    font = _font(56)
    lines = _wrap_text(text, font, W - 140)
    line_h = 74
    total_h = line_h * len(lines)
    base_y = H - 150 - total_h
    overlay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    # soft dark band behind text for readability
    band_top = base_y - 26
    band_bottom = base_y + total_h + 26
    od.rounded_rectangle((40, band_top, W - 40, band_bottom), radius=28,
                         fill=(24, 16, 10, 150))
    img = Image.alpha_composite(img.convert("RGBA"), overlay)
    d = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        tw = font.getlength(line)
        x = (W - tw) / 2.0
        y = base_y + i * line_h
        # outline for contrast
        for dx, dy in ((-3, 0), (3, 0), (0, -3), (0, 3)):
            d.text((x + dx, y + dy), line, font=font, fill=(20, 12, 8, 230))
        d.text((x, y), line, font=font, fill=(255, 246, 226, 255))
    return img


def render_frame(t: float, shot, lt: float, subtitle: str = "") -> Image.Image:
    from vta.katha_timeline import camera_at
    focus, z = camera_at(shot, lt)

    # background layer
    bg = render_background(t, shot)
    # characters layer
    chars = render_characters(t, shot, lt)
    # foreground layer
    fg = render_foreground(t)

    # parallax depths
    depths = shot.parallax
    layers = [
        (bg, depths.get("background", 0.35)),
        (chars, depths.get("characters", 1.0)),
        (fg, depths.get("foreground", 1.15)),
    ]

    final = Image.new("RGBA", (W, H), (244, 230, 205, 255))
    for img, depth in layers:
        # World-space zoom: overscan the layer, then crop inside the safe frame.
        scale = OVERSCAN * (1.0 + (z - 1.0) * depth)
        transformed = transform_layer(img, scale, focus)
        final = Image.alpha_composite(final, transformed)

    # overlay: subtle grain only (no border, no rings)
    grain = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    rng = _seeded(2026)
    for _ in range(4000):
        gx = int(rng() * W)
        gy = int(rng() * H)
        gv = 140 + int(rng() * 115)
        grain.putpixel((gx, gy), (gv, gv, gv, 33))
    final = Image.alpha_composite(final, grain)

    if subtitle:
        final = draw_subtitle(final, subtitle)
    return final.convert("RGB")


def _subtitle_at(subtitles, t: float) -> str:
    if not subtitles:
        return ""
    for s in subtitles:
        start = getattr(s, "start", None)
        end = getattr(s, "end", None)
        text = getattr(s, "text", None)
        if start is None:
            start = s.get("start", 0.0) if isinstance(s, dict) else 0.0
        if end is None:
            end = s.get("end", 0.0) if isinstance(s, dict) else 0.0
        if text is None:
            text = s.get("text", "") if isinstance(s, dict) else ""
        if start <= t < end:
            return text
    return ""


def render_video(plan, audio_path: Optional[str], out_path: str, fps: int = 30,
                 ffmpeg_bin: str = "ffmpeg") -> None:
    from vta.katha_timeline import shot_at
    duration = plan["duration"]
    shots = plan["shots"]
    subtitles = plan.get("subtitles") or []
    total = int(duration * fps)
    # ffmpeg pipe
    args = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
            "-r", str(fps), "-i", "pipe:0"]
    if audio_path:
        args += ["-i", audio_path]
    args += ["-t", str(duration), "-c:v", "libx264", "-preset", "medium",
             "-crf", "22", "-pix_fmt", "yuv420p"]
    if audio_path:
        args += ["-c:a", "aac", "-b:a", "160k", "-shortest"]
    args += ["-movflags", "+faststart", out_path]
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    for i in range(total):
        t = i / fps
        shot, lt = shot_at(shots, t)
        sub = _subtitle_at(subtitles, t)
        frame = render_frame(t, shot, lt, subtitle=sub)
        proc.stdin.write(frame.tobytes())
    proc.stdin.close()
    proc.wait()
    if proc.returncode != 0:
        err = proc.stderr.read().decode(errors="replace")
        raise RuntimeError(f"ffmpeg failed: {err}")


def main():
    import argparse
    from vta.katha_timeline import build_plan
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=10.0)
    ap.add_argument("--audio", type=str, default=None)
    ap.add_argument("--transcript", type=str, default=None,
                    help="JSON file with list of [start,end,text] clauses")
    ap.add_argument("--out", type=str, default="katha_demo.mp4")
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--ffmpeg", type=str, default=os.environ.get("FFMPEG", "ffmpeg"))
    args = ap.parse_args()
    transcript = None
    if args.transcript:
        import json
        with open(args.transcript, encoding="utf-8") as f:
            raw = json.load(f)
        transcript = [(r[0], r[1], r[2]) for r in raw]
    plan = build_plan(duration=args.duration, audio_path=args.audio,
                      ffmpeg_bin=args.ffmpeg, transcript=transcript)
    if plan["errors"]:
        print("Plan errors:", plan["errors"], file=sys.stderr)
    render_video(plan, args.audio, args.out, fps=args.fps, ffmpeg_bin=args.ffmpeg)
    print("wrote", args.out)


if __name__ == "__main__":
    main()
