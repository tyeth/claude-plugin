#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Convert embroidery SVGs written by zigzag to Stitch Slop projects, and back.

zigzag writes an ordinary SVG and keeps the stitching in each shape's `id`:

    trace_3_fill_a=-18_s=0.4_u=0_o=7
    Badge_rim_satin_w=2.2_o=0
    Bristol_nameplate_fill_a=0_o=1_stroke.satin_stroke.o=2

that is, name words, a stitch type, then settings. The <svg> element carries
the document settings in `data-zigzag`, and each shape the chat turn that made
it in `data-zigzag-prompt`. Stitch Slop's Import button reads the shapes and
colours of such a file and none of the settings; this converter reads them as
zigzag itself does (its src/params.rs, svg.rs and document/mod.rs): the 13
stitch types, the bare flags, `stroke.` settings for a filled shape's outline,
settings inherited from groups, an outline sewn whenever there is a stroke
(satin from 1mm wide, else a run), and the design centred on the hoop.

    to-stitchslop  zigzag (or any) SVG  ->  .stitchslop project
    to-svg         .stitchslop project  ->  zigzag SVG

Nothing is guessed silently. A code with no Stitch Slop equivalent, or a setting
with no zigzag code, is reported in the JSON summary on stdout and kept for the
way back:

  * a project gets `x-zigzag` (document) and per-object `x-zigzag` keys;
  * an SVG gets `data-stitchslop` attributes holding the exact objects, so
    project -> SVG -> project returns what went in, as long as the shape's
    path and id were not edited in between.

Standard library only (Python 3.8+), so the plugin installs nothing.
"""

import argparse
import hashlib
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET

SVG_NS = 'http://www.w3.org/2000/svg'
# How finely curves become points, in mm. The points are marked smooth, so the
# app curves through them; this is the largest gap between the curve and the
# chord between two points.
CURVE_TOLERANCE_MM = 0.08
# A join between two curve segments is smooth when their tangents differ by
# less than this.
SMOOTH_JOIN_DEG = 20.0

# The app's legal ranges (params.describe), used only to report a clamp.
SATIN_WIDTH_MM = (0.5, 12.0)
BEAN_REPEATS = (1, 3, 5, 7)  # the app clamps an even count up to the next odd


class ConvertError(Exception):
    """A file this converter cannot read, with a sentence for the user."""


class Report:
    """Warnings, counted: one line per kind of problem, not one per shape."""

    def __init__(self):
        self.counts = {}
        self.order = []

    def add(self, message):
        if message not in self.counts:
            self.order.append(message)
            self.counts[message] = 0
        self.counts[message] += 1

    def lines(self):
        out = []
        for m in self.order:
            n = self.counts[m]
            out.append(m if n == 1 else f'{m} ({n} times)')
        return out


# ----------------------------------------------------------------- numbers --

def num(v):
    """A number as the app writes it: an int when whole, else 4 decimals."""
    v = round(float(v), 4)
    return int(v) if v == int(v) else v


def fmt(v):
    """A number for an SVG attribute or a zigzag code."""
    v = round(float(v), 4)
    s = f'{v:.4f}'.rstrip('0').rstrip('.')
    return '0' if s in ('-0', '') else s


def parse_number(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return num(v) if math.isfinite(v) else None


def hex_colour(value):
    """'#abc', '#aabbcc' or 'aabbcc' -> '#aabbcc'; anything else -> None."""
    if not value:
        return None
    v = value.strip().lower()
    if v.startswith('#'):
        v = v[1:]
    if re.fullmatch(r'[0-9a-f]{3}', v):
        v = ''.join(c * 2 for c in v)
    if re.fullmatch(r'[0-9a-f]{6}', v):
        return '#' + v
    named = {'black': '#000000', 'white': '#ffffff', 'red': '#ff0000', 'green': '#008000', 'blue': '#0000ff'}
    return named.get(v)


# ---------------------------------------------------------------- matrices --

IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)


def mat_mul(m, n):
    """m . n: apply n first, then m (SVG's order for nested transforms)."""
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + c * B, b * A + d * B, a * C + c * D, b * C + d * D,
            a * E + c * F + e, b * E + d * F + f)


def mat_apply(m, p):
    a, b, c, d, e, f = m
    x, y = p
    return (a * x + c * y + e, b * x + d * y + f)


def mat_scale(m):
    """How much the matrix scales a length, on average (for stroke widths)."""
    return math.sqrt(abs(m[0] * m[3] - m[1] * m[2]))


def parse_transform(text):
    m = IDENTITY
    if not text:
        return m
    for name, args in re.findall(r'(matrix|translate|scale|rotate|skewX|skewY)\s*\(([^)]*)\)', text):
        v = [float(x) for x in re.findall(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', args)]
        if name == 'matrix' and len(v) == 6:
            t = tuple(v)
        elif name == 'translate':
            t = (1, 0, 0, 1, v[0] if v else 0, v[1] if len(v) > 1 else 0)
        elif name == 'scale':
            sx = v[0] if v else 1
            t = (sx, 0, 0, v[1] if len(v) > 1 else sx, 0, 0)
        elif name == 'rotate':
            r = math.radians(v[0] if v else 0)
            t = (math.cos(r), math.sin(r), -math.sin(r), math.cos(r), 0, 0)
            if len(v) == 3:
                t = mat_mul(mat_mul((1, 0, 0, 1, v[1], v[2]), t), (1, 0, 0, 1, -v[1], -v[2]))
        elif name == 'skewX':
            t = (1, 0, math.tan(math.radians(v[0])), 1, 0, 0)
        elif name == 'skewY':
            t = (1, math.tan(math.radians(v[0])), 0, 1, 0, 0)
        else:
            continue
        m = mat_mul(m, t)
    return m


# -------------------------------------------------------------- path data --

_PATH_TOKEN = re.compile(r'[MmLlHhVvCcSsQqTtAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?')


def _arc_to_cubics(p0, rx, ry, phi_deg, large, sweep, p1):
    """An SVG elliptical arc as cubic Béziers (the spec's endpoint conversion)."""
    x1, y1 = p0
    x2, y2 = p1
    if rx == 0 or ry == 0 or (x1 == x2 and y1 == y2):
        return [('L', p1)]
    rx, ry = abs(rx), abs(ry)
    phi = math.radians(phi_deg)
    cp, sp = math.cos(phi), math.sin(phi)
    dx, dy = (x1 - x2) / 2, (y1 - y2) / 2
    x1p, y1p = cp * dx + sp * dy, -sp * dx + cp * dy
    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1:
        rx, ry = rx * math.sqrt(lam), ry * math.sqrt(lam)
    num_ = rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    co = math.sqrt(max(0.0, num_ / den)) if den else 0.0
    if large == sweep:
        co = -co
    cxp, cyp = co * rx * y1p / ry, -co * ry * x1p / rx
    cx = cp * cxp - sp * cyp + (x1 + x2) / 2
    cy = sp * cxp + cp * cyp + (y1 + y2) / 2

    def ang(ux, uy, vx, vy):
        return math.atan2(ux * vy - uy * vx, ux * vx + uy * vy)

    t1 = ang(1, 0, (x1p - cxp) / rx, (y1p - cyp) / ry)
    dt = ang((x1p - cxp) / rx, (y1p - cyp) / ry, (-x1p - cxp) / rx, (-y1p - cyp) / ry)
    if not sweep and dt > 0:
        dt -= 2 * math.pi
    elif sweep and dt < 0:
        dt += 2 * math.pi
    n = max(1, int(math.ceil(abs(dt) / (math.pi / 2) - 1e-9)))
    step = dt / n
    k = 4 / 3 * math.tan(step / 4)
    out = []

    def pt(t):
        return (cx + rx * math.cos(t) * cp - ry * math.sin(t) * sp,
                cy + rx * math.cos(t) * sp + ry * math.sin(t) * cp)

    def deriv(t):
        return (-rx * math.sin(t) * cp - ry * math.cos(t) * sp,
                -rx * math.sin(t) * sp + ry * math.cos(t) * cp)

    t = t1
    for _ in range(n):
        a, b = pt(t), pt(t + step)
        da, db = deriv(t), deriv(t + step)
        out.append(('C', (a[0] + k * da[0], a[1] + k * da[1]), (b[0] - k * db[0], b[1] - k * db[1]), b))
        t += step
    out[-1] = ('C', out[-1][1], out[-1][2], p1)
    return out


def parse_path(d):
    """SVG path data -> subpaths: {'start': p, 'segs': [('L', p) | ('C', c1, c2, p)], 'closed': bool}."""
    tokens = _PATH_TOKEN.findall(d or '')
    i = 0
    subpaths = []
    cur = None
    pos = (0.0, 0.0)
    start = (0.0, 0.0)
    cmd = None
    last_c2 = None  # reflection point for S
    last_q = None   # reflection point for T

    def nums(k):
        nonlocal i
        vals = []
        for _ in range(k):
            if i >= len(tokens) or re.fullmatch(r'[A-Za-z]', tokens[i]):
                raise ConvertError(f'Path data ends early near "{" ".join(tokens[max(0, i - 4):i + 1])}".')
            vals.append(float(tokens[i]))
            i += 1
        return vals

    while i < len(tokens):
        tok = tokens[i]
        if re.fullmatch(r'[A-Za-z]', tok):
            cmd = tok
            i += 1
        elif cmd is None:
            raise ConvertError('Path data does not start with a command.')
        elif cmd in 'Mm':
            cmd = 'L' if cmd == 'M' else 'l'  # extra pairs after M are lines
        rel = cmd.islower()
        c = cmd.upper()
        if c == 'Z':
            if cur is not None:
                cur['closed'] = True
                pos = start
            cur = None
            last_c2 = last_q = None
            continue
        if c == 'M':
            x, y = nums(2)
            pos = (pos[0] + x, pos[1] + y) if rel else (x, y)
            start = pos
            cur = {'start': pos, 'segs': [], 'closed': False}
            subpaths.append(cur)
            last_c2 = last_q = None
            cmd = 'l' if rel else 'L'
            continue
        if cur is None:  # a drawing command straight after Z continues from the start
            cur = {'start': pos, 'segs': [], 'closed': False}
            subpaths.append(cur)
            start = pos

        def absp(x, y):
            return (pos[0] + x, pos[1] + y) if rel else (x, y)

        if c == 'L':
            p = absp(*nums(2))
            cur['segs'].append(('L', p))
            last_c2 = last_q = None
        elif c == 'H':
            (x,) = nums(1)
            p = (pos[0] + x if rel else x, pos[1])
            cur['segs'].append(('L', p))
            last_c2 = last_q = None
        elif c == 'V':
            (y,) = nums(1)
            p = (pos[0], pos[1] + y if rel else y)
            cur['segs'].append(('L', p))
            last_c2 = last_q = None
        elif c == 'C':
            v = nums(6)
            c1, c2, p = absp(v[0], v[1]), absp(v[2], v[3]), absp(v[4], v[5])
            cur['segs'].append(('C', c1, c2, p))
            last_c2, last_q = c2, None
        elif c == 'S':
            v = nums(4)
            c1 = (2 * pos[0] - last_c2[0], 2 * pos[1] - last_c2[1]) if last_c2 else pos
            c2, p = absp(v[0], v[1]), absp(v[2], v[3])
            cur['segs'].append(('C', c1, c2, p))
            last_c2, last_q = c2, None
        elif c in 'QT':
            if c == 'Q':
                v = nums(4)
                q, p = absp(v[0], v[1]), absp(v[2], v[3])
            else:
                v = nums(2)
                q = (2 * pos[0] - last_q[0], 2 * pos[1] - last_q[1]) if last_q else pos
                p = absp(v[0], v[1])
            c1 = (pos[0] + 2 / 3 * (q[0] - pos[0]), pos[1] + 2 / 3 * (q[1] - pos[1]))
            c2 = (p[0] + 2 / 3 * (q[0] - p[0]), p[1] + 2 / 3 * (q[1] - p[1]))
            cur['segs'].append(('C', c1, c2, p))
            last_c2, last_q = None, q
        elif c == 'A':
            v = nums(7)
            p = absp(v[5], v[6])
            cur['segs'].extend(_arc_to_cubics(pos, v[0], v[1], v[2], bool(v[3]), bool(v[4]), p))
            last_c2 = last_q = None
        else:
            raise ConvertError(f'Unknown path command "{cmd}".')
        pos = cur['segs'][-1][-1]
    return [s for s in subpaths if s['segs']]


def shape_to_path(el, tag):
    """The basic shapes, as path data, so everything below handles one thing."""
    g = lambda k, dflt=0.0: float(el.get(k, dflt) or dflt)
    if tag == 'rect':
        x, y, w, h = g('x'), g('y'), g('width'), g('height')
        if w <= 0 or h <= 0:
            return None
        rx = el.get('rx'); ry = el.get('ry')
        rx = float(rx if rx is not None else (ry or 0)); ry = float(ry if ry is not None else rx)
        rx, ry = min(rx, w / 2), min(ry, h / 2)
        if rx <= 0 or ry <= 0:
            return f'M{x},{y} H{x + w} V{y + h} H{x} Z'
        return (f'M{x + rx},{y} H{x + w - rx} A{rx},{ry} 0 0 1 {x + w},{y + ry} V{y + h - ry} '
                f'A{rx},{ry} 0 0 1 {x + w - rx},{y + h} H{x + rx} A{rx},{ry} 0 0 1 {x},{y + h - ry} '
                f'V{y + ry} A{rx},{ry} 0 0 1 {x + rx},{y} Z')
    if tag in ('circle', 'ellipse'):
        cx, cy = g('cx'), g('cy')
        rx = g('r') if tag == 'circle' else g('rx')
        ry = g('r') if tag == 'circle' else g('ry')
        if rx <= 0 or ry <= 0:
            return None
        return f'M{cx + rx},{cy} A{rx},{ry} 0 1 1 {cx - rx},{cy} A{rx},{ry} 0 1 1 {cx + rx},{cy} Z'
    if tag == 'line':
        return f"M{g('x1')},{g('y1')} L{g('x2')},{g('y2')}"
    if tag in ('polyline', 'polygon'):
        pts = re.findall(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', el.get('points', ''))
        if len(pts) < 4:
            return None
        pairs = [f'{pts[k]},{pts[k + 1]}' for k in range(0, len(pts) - 1, 2)]
        return 'M' + ' L'.join(pairs) + (' Z' if tag == 'polygon' else '')
    return None


# ------------------------------------------------------- curves -> vertices --

def _dist_to_chord(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dy)
    if L == 0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    return abs((p[0] - a[0]) * dy - (p[1] - a[1]) * dx) / L


def _flatten_cubic(p0, c1, c2, p3, tol, out, depth=0):
    """Points along a cubic, excluding p0, including p3 (adaptive subdivision)."""
    if depth > 16 or max(_dist_to_chord(c1, p0, p3), _dist_to_chord(c2, p0, p3)) <= tol:
        out.append(p3)
        return
    m = lambda a, b: ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
    p01, p12, p23 = m(p0, c1), m(c1, c2), m(c2, p3)
    p012, p123 = m(p01, p12), m(p12, p23)
    mid = m(p012, p123)
    _flatten_cubic(p0, p01, p012, mid, tol, out, depth + 1)
    _flatten_cubic(mid, p123, p23, p3, tol, out, depth + 1)


def _direction(a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L = math.hypot(dx, dy)
    return (dx / L, dy / L) if L > 1e-12 else None


def _seg_tangents(start, seg):
    """(direction leaving start, direction arriving at the end) of one segment."""
    end = seg[-1]
    if seg[0] == 'L':
        d = _direction(start, end)
        return d, d
    _, c1, c2, _ = seg
    out_d = _direction(start, c1) or _direction(start, c2) or _direction(start, end)
    in_d = _direction(c2, end) or _direction(c1, end) or _direction(start, end)
    return out_d, in_d


def _smooth_join(in_d, out_d):
    if not in_d or not out_d:
        return False
    cosang = max(-1.0, min(1.0, in_d[0] * out_d[0] + in_d[1] * out_d[1]))
    return math.degrees(math.acos(cosang)) < SMOOTH_JOIN_DEG


def subpath_to_ring(sub, m, tol):
    """A transformed subpath -> (points, smooth flags, closed). Curves become
    smooth points the app curves through; straight runs keep sharp corners."""
    tp = lambda p: mat_apply(m, p)
    start = tp(sub['start'])
    segs = []
    for s in sub['segs']:
        segs.append(('L', tp(s[1])) if s[0] == 'L' else ('C', tp(s[1]), tp(s[2]), tp(s[3])))
    pts = [start]
    smooth = [False]
    prev_in = None
    first_out = None
    pos = start
    for k, s in enumerate(segs):
        out_d, in_d = _seg_tangents(pos, s)
        if k == 0:
            first_out = out_d
        else:
            smooth[-1] = (s[0] == 'C' or segs[k - 1][0] == 'C') and _smooth_join(prev_in, out_d)
        if s[0] == 'L':
            pts.append(s[1]); smooth.append(False)
        else:
            inner = []
            _flatten_cubic(pos, s[1], s[2], s[3], tol, inner)
            for q in inner[:-1]:
                pts.append(q); smooth.append(True)
            pts.append(inner[-1]); smooth.append(False)
        prev_in = in_d
        pos = s[-1]
    closed = sub['closed'] or math.hypot(pos[0] - start[0], pos[1] - start[1]) < 1e-6
    if closed and len(pts) > 1 and math.hypot(pts[-1][0] - pts[0][0], pts[-1][1] - pts[0][1]) < 1e-6:
        last_curved = segs[-1][0] == 'C' or segs[0][0] == 'C'
        smooth[0] = last_curved and _smooth_join(prev_in, first_out)
        pts.pop(); smooth.pop()
    # Drop points closer than 0.01mm to the one before: they add nothing.
    keep_p, keep_s = [pts[0]], [smooth[0]]
    for p, s in zip(pts[1:], smooth[1:]):
        if math.hypot(p[0] - keep_p[-1][0], p[1] - keep_p[-1][1]) >= 0.01:
            keep_p.append(p); keep_s.append(s)
        else:
            keep_s[-1] = keep_s[-1] and s
    return keep_p, keep_s, closed


def ring_area(pts):
    a = 0.0
    for k in range(len(pts)):
        x1, y1 = pts[k]; x2, y2 = pts[(k + 1) % len(pts)]
        a += x1 * y2 - x2 * y1
    return a / 2


def point_in_ring(p, ring):
    x, y = p
    inside = False
    n = len(ring)
    for k in range(n):
        x1, y1 = ring[k]; x2, y2 = ring[(k + 1) % n]
        if (y1 > y) != (y2 > y):
            if x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
    return inside


def nest_rings(rings):
    """Closed rings -> [(outer index, [hole indices])] by even-odd containment."""
    n = len(rings)
    areas = [abs(ring_area(r[0])) for r in rings]
    contains = [[j for j in range(n) if j != i and areas[j] > areas[i]
                 and point_in_ring(_probe_point(rings[i][0]), rings[j][0])] for i in range(n)]
    depth = [len(c) for c in contains]
    groups = {i: [] for i in range(n) if depth[i] % 2 == 0}
    for i in range(n):
        if depth[i] % 2 == 1:
            parents = [j for j in contains[i] if depth[j] == depth[i] - 1]
            if parents:
                groups[min(parents, key=lambda j: areas[j])].append(i)
            else:
                groups[i] = []
    return sorted(groups.items())


def _probe_point(pts):
    """A point inside the ring's neighbourhood: a vertex nudged off the edge is
    unreliable, so take the vertex itself; rings in embroidery art don't cross."""
    return pts[0]


def to_verts(pts, smooth):
    return [[num(x), num(y), 0, True] if s else [num(x), num(y)] for (x, y), s in zip(pts, smooth)]


# ------------------------------------------------------------ zigzag codes --
#
# zigzag's own rules, from its params.rs and svg.rs: an id is tokens split on
# spaces, underscores, commas and semicolons, after Illustrator's `_xHH_`
# escapes are decoded. A token is a stitch type, a bare flag, key=value, a
# `stroke.`-prefixed one of those (the outline's own), a `#N` uniqueness
# suffix, or a word of the name. The last stitch type wins. Groups' settings
# reach everything inside them; the element's own win.

ZZ_KINDS = {
    'fill': 'fill', 'tatami': 'fill', 'satin': 'satin', 'run': 'run', 'running': 'run',
    'skip': 'skip', 'off': 'skip', 'nostitch': 'skip', 'contour': 'contour',
    'blanket': 'blanket', 'estitch': 'blanket', 'applique': 'applique', 'appliqué': 'applique',
    'manual': 'manual', 'meander': 'meander', 'ripple': 'ripple', 'cross': 'cross',
    'crossstitch': 'cross', 'cross-stitch': 'cross', 'tartan': 'tartan', 'plaid': 'tartan',
    'motif': 'motif',
}
ZZ_FLAGS = {'border', 'trimbefore', 'trim', 'spiral', 'stop', 'even', 'overlap', 'cut', 'mitred'}
ZZ_KEY_ALIASES = {
    'angle': 'a', 'spacing': 's', 'd': 's', 'density': 's', 'len': 'l', 'length': 'l',
    'underlay': 'u', 'pull': 'pc', 'repeats': 'r', 'width': 'w', 'thread': 't', 'order': 'o',
    'start': 'st', 'end': 'en',
}
# Every key zigzag reads as a setting (the rest, like lettering's type= and
# txt=, belong to the element alone and are not inherited from groups).
ZZ_SETTING_KEYS = {
    'a', 's', 'l', 'u', 'ul', 'pc', 'r', 'w', 'border', 'ss', 't', 'o', 'split', 'lean', 'even',
    'overlap', 'cut', 'mitred', 'rails', 'st', 'en', 'trim', 'trimbefore', 'hide', 'lock', 'keep',
    'spiral', 'style', 'colors', 'sett', 'cell', 'fade', 'motif', 'tile', 'layout', 'join', 'set',
    'letters', 'via', 'stop', 'fu', 'ui',
}
# An outline narrower than this (mm) with no stitch type is sewn as a run,
# else as satin (zigzag: `width >= 10.0` units of 0.1mm).
ZZ_SATIN_FROM_MM = 1.0
ZZ_BORDER_SATIN_MM = 2.0    # zigzag's OUTLINE_SATIN_WIDTH
ZZ_FILL_ANGLE = 0           # zigzag's FILL_ANGLE: an unset fill angle is 0, whatever the fabric
ZZ_APPLIQUE_SATIN_MM = 3.0  # zigzag's APPLIQUE_WIDTH

# zigzag's satin underlay passes -> Stitch Slop underlay layers, in zigzag's
# order (its bit order: center, contour, zigzag).
ZZ_UNDERLAY = {'center': 'centerRun', 'c': 'centerRun', 'contour': 'edgeRun', 'edge': 'edgeRun',
               'e': 'edgeRun', 'zigzag': 'zigzag', 'z': 'zigzag'}
SS_UNDERLAY_TO_ZZ = {'centerRun': 'center', 'edgeRun': 'contour', 'zigzag': 'zigzag'}
SS_UNDERLAY_ORDER = ('centerRun', 'edgeRun', 'zigzag')
# The underlay types each Stitch Slop treatment takes (object.describe).
UNDERLAY_TYPES = {
    'tatami': {'tatami', 'edgeRun', 'zigzag'},
    'satinArea': {'tatami', 'edgeRun', 'zigzag'},
    'satinStroke': {'centerRun', 'edgeRun', 'zigzag'},
}
# Treatments whose shape is an area with holes; the rest sew along lines.
AREA_TREATMENTS = {'tatami', 'satinArea', 'contour', 'meander'}


def decode_illustrator_id(raw):
    return re.sub(r'_x([0-9A-Fa-f]{2})_', lambda m: chr(int(m.group(1), 16)), raw or '')


def canon_key(k):
    k = k.lower()
    return ZZ_KEY_ALIASES.get(k, k)


def _new_part():
    return {'kind': None, 'kind_token': None, 'codes': {}, 'flags': []}


def parse_zigzag_id(raw_id):
    """An id -> {'name', 'main': part, 'stroke': part, 'extra': [#N tokens]}.
    A part is {'kind', 'kind_token', 'codes': {key as written: raw value},
    'flags': [bare flags as written]}. Values are kept as written, so writing
    them back changes nothing zigzag reads."""
    out = {'name': '', 'main': _new_part(), 'stroke': _new_part(), 'extra': []}
    if not raw_id:
        return out
    words = []
    for tok in re.split(r'[ _,;]', decode_illustrator_id(raw_id)):
        if not tok:
            continue
        low = tok.lower()
        part = out['main']
        if low.startswith('stroke.'):
            part, tok, low = out['stroke'], tok[7:], low[7:]
        if low in ZZ_KINDS:
            part['kind'], part['kind_token'] = ZZ_KINDS[low], tok
        elif low in ZZ_FLAGS:
            part['flags'].append(tok)
        elif '=' in tok:
            k, _, v = tok.partition('=')
            part['codes'][k] = v
        elif part is out['stroke']:
            part['flags'].append(tok)
        elif tok.startswith('#'):
            out['extra'].append(tok)
        elif tok.endswith('-') and (low[:-1] in ZZ_KINDS or low[:-1] in ZZ_FLAGS):
            words.append(tok[:-1])  # a name word make_zigzag_id kept from reading as a setting
        else:
            words.append(tok)
    out['name'] = ' '.join(words)
    return out


def has_settings(parsed):
    return any(p['kind'] or p['codes'] or p['flags'] for p in (parsed['main'], parsed['stroke']))


def settings_of(part, settings_only=False):
    """A part's tokens as zigzag reads them: canonical key -> raw value, with
    'kind' for the stitch type and bare flags as '1'."""
    s = {}
    if part['kind']:
        s['kind'] = part['kind']
    for f in part['flags']:
        if f.lower() in ZZ_FLAGS:
            s[f.lower()] = '1'
    for k, v in part['codes'].items():
        c = canon_key(k)
        if not settings_only or c in ZZ_SETTING_KEYS:
            s[c] = v
    return s


def _enc(v):
    """A value for an id: only what would split it is escaped. (Values read
    from a file are kept as written, escapes and all.)"""
    return re.sub(r'[ _,;]', lambda m: f'%{ord(m.group(0)):02X}', str(v))


def make_zigzag_id(name, main, stroke=None, extra=()):
    """name + main part (+ stroke part) -> an id zigzag reads back the same."""
    base = re.sub(r'[\s_,;]+', '-', (name or '').strip()).strip('-')
    words = [w for w in base.split('-') if w] or ['shape']
    # A name word that zigzag would read as a setting gets a suffix.
    # A name word that zigzag would read as a setting is changed so it reads
    # as a name: a stitch type or flag gets a '-' (dropped again on reading),
    # '=' becomes '-', and a leading 'stroke.' or '#' loses its marker.
    def as_name(w):
        w = w.replace('=', '-')
        if w.lower().startswith('stroke.'):
            w = 'stroke-' + w[7:]
        w = w.lstrip('#') or 'n'
        return w + '-' if (w.lower() in ZZ_KINDS or w.lower() in ZZ_FLAGS) else w
    words = [as_name(w) for w in words]
    parts = ['_'.join(words)]
    for prefix, p in (('', main), ('stroke.', stroke or _new_part())):
        if p.get('kind_token'):
            parts.append(prefix + p['kind_token'])
        for f in p['flags']:
            parts.append(prefix + f)
        for k, v in p['codes'].items():
            parts.append(f'{prefix}{k}={_enc(v)}')
    parts.extend(extra)
    return '_'.join(parts)


def parse_header(text):
    out = {}
    for item in (text or '').split():
        k, _, v = item.partition('=')
        if k:
            out[k] = v
    return out


def format_header(fields):
    return ' '.join(f'{k}={v}' for k, v in fields.items())


# ======================================================== SVG -> project ====

def _local(tag):
    return tag.rsplit('}', 1)[-1] if isinstance(tag, str) else ''


_STYLE_KEYS = ('fill', 'stroke', 'stroke-width', 'display', 'visibility', 'fill-rule',
               'fill-opacity', 'stroke-opacity', 'opacity')
_INHERITED = ('fill', 'stroke', 'stroke-width', 'visibility', 'fill-rule', 'fill-opacity', 'stroke-opacity')


def _style(el):
    """Presentation attributes, with style="" winning, as SVG says."""
    s = {k: el.get(k) for k in _STYLE_KEYS if el.get(k) is not None}
    for decl in (el.get('style') or '').split(';'):
        k, _, v = decl.partition(':')
        if k.strip() in _STYLE_KEYS:
            s[k.strip()] = v.strip()
    return s


def _length_mm(text):
    m = re.fullmatch(r'\s*([-+]?(?:\d+\.?\d*|\.\d+))\s*(mm|cm|in|px|pt)?\s*', text or '')
    if not m:
        return None
    v = float(m.group(1))
    return v * {'mm': 1, 'cm': 10, 'in': 25.4, 'pt': 25.4 / 72, 'px': 25.4 / 96, None: 25.4 / 96}[m.group(2)]


def _object_id(seed, n):
    return f'o_zz{seed}{n:x}'


def _blank_object(oid, name, treatment, closed, verts, holes, colour):
    return {
        'id': oid, 'name': name, 'treatment': treatment, 'closed': closed,
        'verts': verts, 'holes': holes, 'angleLines': [], 'lines': [],
        'startAt': None, 'endAt': None, 'centerAt': None, 'optimize': False,
        'threadRgb': colour, 'params': {}, 'removeOverlaps': False,
        'coverBelow': False, 'visible': True, 'locked': False,
    }


def _bean_repeats(r):
    return next(v for v in BEAN_REPEATS if v >= min(max(r, 1), 7))


def treatment_for(kind, part, s, report=None):
    """zigzag's stitch type, on a fill or a stroke -> Stitch Slop treatment.
    `s` is the part's settings (for r= and border)."""
    warn = report.add if report else (lambda m: None)
    r = parse_number(s.get('r'))
    line = 'bean' if (r is not None and r > 1) else 'run'
    if part == 'stroke':
        if kind == 'satin':
            return 'satinStroke'
        if kind == 'blanket':
            return 'motif'
        if kind in ('run', 'manual', 'skip'):
            if kind == 'manual':
                warn('zigzag "manual" (every point a needle point) became a run, which spaces its own stitches')
            return line
        warn(f'zigzag "{kind}" on an outline became a run')
        return line
    if kind == 'fill':
        return 'tatami'
    if kind == 'satin':
        return 'satinStroke' if s.get('border') == '1' else 'satinArea'
    if kind in ('run', 'manual', 'skip'):
        if kind == 'manual':
            warn('zigzag "manual" (every point a needle point) became a run, which spaces its own stitches')
        return line
    if kind in ('contour', 'meander'):
        return kind
    if kind == 'ripple':
        warn('zigzag "ripple" (open rows following the outline) became a contour fill')
        return 'contour'
    if kind == 'blanket':
        return 'motif'
    if kind == 'applique':
        warn('zigzag "applique" became its satin cover only: add the placement line and stops in the app')
        return 'satinStroke'
    warn(f'zigzag "{kind}" has no Stitch Slop stitch type; it became a tatami fill')
    return 'tatami'


def _point_along(pts, closed, t):
    """The point a fraction t (0–1) of the way along a ring or line."""
    seq = pts + [pts[0]] if closed else pts
    lens = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(seq, seq[1:])]
    total = sum(lens)
    if total == 0:
        return [num(pts[0][0]), num(pts[0][1])]
    d = (t % 1.0) * total
    for (a, b), L in zip(zip(seq, seq[1:]), lens):
        if d <= L and L > 0:
            f = d / L
            return [num(a[0] + (b[0] - a[0]) * f), num(a[1] + (b[1] - a[1]) * f)]
        d -= L
    return [num(seq[-1][0]), num(seq[-1][1])]


def _fraction_along(pts, closed, p):
    """Where on a ring or line (0–1) a point lies nearest."""
    seq = pts + [pts[0]] if closed else pts
    best, at, run_ = None, 0.0, 0.0
    for a, b in zip(seq, seq[1:]):
        dx, dy = b[0] - a[0], b[1] - a[1]
        L = math.hypot(dx, dy)
        f = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (L * L))) if L else 0.0
        dist = math.hypot(a[0] + dx * f - p[0], a[1] + dy * f - p[1])
        if best is None or dist < best:
            best, at = dist, run_ + L * f
        run_ += L
    return round(at / run_, 4) if run_ else 0.0


def _underlay_layers(value):
    """zigzag ul= -> Stitch Slop layers ([] for none), or None if unreadable."""
    v = value.lower()
    if v in ('none', '0'):
        return []
    found = set()
    for part in re.split(r'[+|/]', v):
        if part not in ZZ_UNDERLAY:
            return None
        found.add(ZZ_UNDERLAY[part])
    return [{'type': t} for t in SS_UNDERLAY_ORDER if t in found]


def _fill_underlay_layers(value):
    """zigzag fu= -> Stitch Slop layers ([] for none), or None if unreadable."""
    v = value.lower()
    if v in ('none', '0'):
        return []
    found = set()
    for part in re.split(r'[+|/]', v):
        if part in ('walk', 'w'):
            found.add('edgeRun')
        elif part in ('rows', 'r'):
            found.add('tatami')
        else:
            return None
    return [{'type': t} for t in ('edgeRun', 'tatami') if t in found]


# What each Stitch Slop treatment takes from zigzag's numbers.
NUMBER_KEYS = {
    'tatami': {'a': 'angleDeg', 's': 'rowSpacingMm', 'l': 'stitchLengthMm', 'pc': 'pullCompensationMm'},
    'contour': {'s': 'rowSpacingMm', 'l': 'stitchLengthMm'},
    'meander': {'s': 'spacingMm', 'l': 'stitchLengthMm'},
    'satinArea': {'s': 'spacingMm', 'pc': 'pullCompensationMm'},
    'satinStroke': {'s': 'spacingMm', 'w': 'widthMm', 'pc': 'pullCompensationMm'},
    'run': {'l': 'stitchLengthMm'},
    'bean': {'l': 'stitchLengthMm', 'r': 'beanRepeats'},
    'motif': {'s': 'lengthMm', 'w': 'widthMm'},
}
# Keys read for every treatment.
COMMON_KEYS = {'kind', 'o', 't', 'u', 'ul', 'fu', 'ui', 'hide', 'lock', 'trimbefore', 'st', 'en'}


# zigzag's own bookkeeping, kept for the way back without a warning: set=agent
# marks what its agent made; letters= is how a text's letters join.
QUIET_KEYS = {'set', 'letters'}


def mapped_keys(treatment):
    # (r chooses between run and bean, so a run reads it too.)
    return set(NUMBER_KEYS.get(treatment, {})) | COMMON_KEYS | ({'r'} if treatment == 'run' else set())


def apply_settings(obj, kind, s, report, width_mm=None, inherited=()):
    """zigzag settings (canonical) -> Stitch Slop settings on one object. Only
    what a setting states is written: anything absent stays inherited."""
    t = obj['treatment']
    p = obj['params']
    if t == 'tatami' and parse_number(s.get('a')) is None:
        # zigzag's fill angle is a fixed 0 when unset (params.rs FILL_ANGLE),
        # not a fabric's; Stitch Slop's unset angle is its own, so say it.
        p['angleDeg'] = ZZ_FILL_ANGLE
    for key, target in NUMBER_KEYS.get(t, {}).items():
        v = parse_number(s.get(key))
        if v is None:
            continue
        if key == 'a':
            v = num(v % 180)
        if key == 'r':
            v = _bean_repeats(v)
            if v != parse_number(s['r']):
                report.add(f'zigzag r={s["r"]} (passes) became bean repeats {v}: the app allows only 1, 3, 5 or 7')
        p[target] = v
    if t == 'satinStroke' and 'widthMm' not in p:
        w = width_mm
        if kind == 'satin' and s.get('border') == '1':
            w = ZZ_BORDER_SATIN_MM
        elif kind == 'applique':
            w = ZZ_APPLIQUE_SATIN_MM
        if w is not None:
            p['widthMm'] = num(w)
    if t == 'satinStroke':
        lo, hi = SATIN_WIDTH_MM
        if not lo <= p.get('widthMm', lo) <= hi:
            report.add(f'A satin {p["widthMm"]}mm wide is outside the app\'s {lo} to {hi}mm; the app will clamp it')
    if t == 'motif' and kind == 'blanket':
        p['preset'] = 'estitch'
    c = hex_colour(s.get('t'))
    if c:
        obj['threadRgb'] = c
    if s.get('u', '').lower() in ('0', 'off', 'no', 'false'):
        obj['underlay'] = []
    elif 'ul' in s:
        layers = _underlay_layers(s['ul'])
        legal = UNDERLAY_TYPES.get(t, set()) if t in ('satinStroke', 'satinArea') else set()
        if layers is None:
            report.add(f'zigzag ul={s["ul"]} is not an underlay zigzag reads; it was ignored')
        elif not t.startswith('satin'):
            pass  # zigzag reads ul only on satins
        elif all(L['type'] in legal for L in layers):
            if len(layers) > 2:
                report.add('zigzag asked for three underlay passes; Stitch Slop sews at most two, so the zigzag pass was left out')
                layers = layers[:2]
            obj['underlay'] = layers
        else:
            report.add(f'zigzag ul={s["ul"]} asks for an underlay a Stitch Slop {t} cannot take; '
                       'it keeps the fabric\'s (the code is kept for the way back)')
    if 'fu' in s and t == 'tatami' and obj.get('underlay') != []:
        # zigzag 0.1.19: a fill's own passes, walk (a run just inside the edge,
        # Stitch Slop's edgeRun) then rows (across the fill's, its tatami).
        layers = _fill_underlay_layers(s['fu'])
        if layers is None:
            report.add(f'zigzag fu={s["fu"]} is not a fill underlay zigzag reads; it was ignored')
        else:
            obj['underlay'] = layers
    inset = parse_number(s.get('ui'))
    if inset is not None:
        layers = [L for L in obj.get('underlay') or [] if L['type'] in ('edgeRun', 'centerRun', 'zigzag')]
        for L in layers:
            L['insetMm'] = num(min(max(inset, 0), 3))
        if not layers:
            report.add(f'zigzag ui={s["ui"]} (underlay inset) has nothing to set on a {t} whose underlay is the fabric\'s; '
                       'kept for the way back')
    if s.get('hide') in ('1', 'on', 'yes', 'true') or kind == 'skip':
        obj['visible'] = False
    if s.get('lock') in ('1', 'on', 'yes', 'true'):
        obj['locked'] = True
    if s.get('trimbefore') in ('1', 'on', 'yes', 'true'):
        obj['connectors'] = {'autoCutMm': 0}
    known = mapped_keys(t) | ({'border'} if kind == 'satin' else set()) | QUIET_KEYS  # (st/en: see _place_ends)
    if 'type' in s or 'txt' in s:
        report.add(f'Lettering{" " + repr(s["txt"]) if "txt" in s else ""} came in as stitched shapes, not live text; '
                   'its font settings are kept for the way back')
        known |= {'type', 'txt'}
    for k, v in s.items():
        if k not in known and k not in inherited:
            report.add(f'zigzag "{k}={v}" has no Stitch Slop setting on a {t}; kept in x-zigzag for the way back')


# The app strips ' " & < > from the strings of keys it doesn't know when it
# opens a project (checked live: "that's" came back "thats"), and keeps %. So
# the strings in an object's x-zigzag note are written with those, and %,
# escaped as %XX, and the note says so; one without `enc` is read as it is.
_NOTE_STRINGS = ('id', 'prompt', 'header')


def note_out(x):
    out = dict(x)
    for k in _NOTE_STRINGS:
        if isinstance(out.get(k), str):
            out[k] = re.sub(r'[%\'"&<>]', lambda m: f'%{ord(m.group(0)):02X}', out[k])
    out['enc'] = 1
    return out


def note_in(o):
    """An object's x-zigzag note, readable: {} if it has none."""
    x = o.get('x-zigzag')
    if not isinstance(x, dict):
        return {}
    x = dict(x)
    if x.get('enc') == 1:
        for k in _NOTE_STRINGS:
            if isinstance(x.get(k), str):
                x[k] = re.sub(r'%([0-9A-Fa-f]{2})', lambda m: chr(int(m.group(1), 16)), x[k])
    return x


def _place_ends(objs, s, part):
    """st=/en= -> startAt/endAt, as zigzag measures them (design.rs
    outline_at): by length along a fill's biggest ring, or a stroke's first
    line, from its first point. They go on the object that ring or line is."""
    if not objs or (s.get('st') is None and s.get('en') is None):
        return
    if part == 'fill':
        host = max(objs, key=lambda o: abs(ring_area([(v[0], v[1]) for v in o['verts']])))
    else:
        host = objs[0]
    pts = [(v[0], v[1]) for v in host['verts']]
    for key, field in (('st', 'startAt'), ('en', 'endAt')):
        v = parse_number(s.get(key))
        if v is not None and len(pts) >= 2:
            host[field] = _point_along(pts, host['closed'], v)


def _gradient_colours(root):
    """id -> first stop colour, for fill="url(#id)" (zigzag sews a gradient
    in its first stop's colour)."""
    out = {}
    for el in root.iter():
        if _local(el.tag) in ('linearGradient', 'radialGradient') and el.get('id'):
            for stop in el:
                if _local(stop.tag) == 'stop':
                    c = stop.get('stop-color') or _style_value(stop.get('style'), 'stop-color')
                    if hex_colour(c):
                        out[el.get('id')] = hex_colour(c)
                        break
    return out


def _style_value(style, key):
    for decl in (style or '').split(';'):
        k, _, v = decl.partition(':')
        if k.strip() == key:
            return v.strip()
    return None


def _merge(parent, child):
    out = dict(parent)
    out.update(child)
    return out


def svg_to_project(svg_text, *, title=None, place='auto', source_name=None, tol=CURVE_TOLERANCE_MM):
    try:
        root = ET.fromstring(svg_text)
    except ET.ParseError as e:
        raise ConvertError(f'This is not a readable SVG: {e}.') from e
    if _local(root.tag) != 'svg':
        raise ConvertError('This file is XML but not an SVG.')
    report = Report()
    gradients = _gradient_colours(root)

    header = parse_header(root.get('data-zigzag') or root.get('data-threadline'))
    own = None
    if root.get('data-stitchslop'):
        try:
            own = json.loads(root.get('data-stitchslop'))
        except ValueError:
            report.add('The file\'s data-stitchslop document settings are unreadable and were ignored')

    hoop = None
    if 'hoop' in header:
        m = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)\s*', header['hoop'])
        if m:
            hoop = {'w': num(m.group(1)), 'h': num(m.group(2))}
    vb = [float(v) for v in re.findall(r'[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?', root.get('viewBox', ''))]
    width_mm, height_mm = _length_mm(root.get('width')), _length_mm(root.get('height'))
    if len(vb) == 4 and vb[2] > 0 and vb[3] > 0:
        sx = (width_mm / vb[2]) if width_mm else 25.4 / 96
        sy = (height_mm / vb[3]) if height_mm else sx
        base = (sx, 0, 0, sy, -vb[0] * sx, -vb[1] * sy)
        if hoop is None:
            hoop = {'w': num(width_mm or vb[2] * sx), 'h': num(height_mm or vb[3] * sy)}
    else:
        base = (25.4 / 96, 0, 0, 25.4 / 96, 0, 0)
        if hoop is None:
            hoop = {'w': 100, 'h': 100}
    if own and isinstance(own.get('hoop'), dict):
        hoop = own['hoop']

    seed = hashlib.sha1(svg_text.encode('utf-8', 'replace')).hexdigest()[:6]
    counter = [0]

    def next_id():
        counter[0] += 1
        return _object_id(seed, counter[0])

    units = []  # ((order, document position), [objects])
    restored = [0]
    position = [0]
    header_raw = root.get('data-zigzag') or root.get('data-threadline')

    def walk(el, m, style, group_main, group_stroke):
        tag = _local(el.tag)
        if tag in ('defs', 'clipPath', 'mask', 'symbol', 'metadata', 'title', 'desc', 'style',
                   'pattern', 'marker', 'linearGradient', 'radialGradient'):
            return
        st = {k: v for k, v in style.items() if k in _INHERITED}
        st.update(_style(el))
        if st.get('display') == 'none':
            return
        if tag not in ('svg', 'g', 'a') and st.get('visibility') in ('hidden', 'collapse'):
            return
        m = mat_mul(m, parse_transform(el.get('transform')))
        if tag in ('svg', 'g', 'a'):
            if el is not root and el.get('id'):
                parsed = parse_zigzag_id(el.get('id'))
                group_main = _merge(group_main, settings_of(parsed['main'], settings_only=True))
                group_stroke = _merge(group_stroke, settings_of(parsed['stroke'], settings_only=True))
            for child in el:
                walk(child, m, st, group_main, group_stroke)
            return
        if tag == 'path':
            d = el.get('d')
        else:
            d = shape_to_path(el, tag)
            if d is None:
                if tag in ('text', 'image', 'use', 'foreignObject'):
                    report.add(f'An SVG <{tag}> was skipped: only shapes and paths carry stitches here')
                return
        position[0] += 1
        handle_shape(el, d, m, st, group_main, group_stroke, position[0])

    def paint(value, opacity):
        if value in (None, 'none', 'transparent'):
            return None
        if parse_number(opacity) == 0:
            return None
        g = re.fullmatch(r'\s*url\(\s*#([^)]+)\)\s*', value)
        if g:
            c = gradients.get(g.group(1).strip())
            if c is None:
                report.add('A paint that is not a colour or gradient was sewn in black, as zigzag does')
            return c or '#000000'
        c = hex_colour(value)
        if c is None:
            report.add(f'A colour "{value}" is not a plain hex colour; it was sewn in black')
        return c or '#000000'

    def handle_shape(el, d, m, st, group_main, group_stroke, index):
        raw_id = el.get('id') or ''
        stash = el.get('data-stitchslop')
        if stash:
            try:
                s = json.loads(stash)
            except ValueError:
                s = None
                report.add('A shape\'s data-stitchslop is unreadable; it was converted from its codes instead')
            if s and s.get('id') == raw_id and s.get('d') == _hash(d):
                for k, (o_at, objs) in enumerate(s.get('units') or []):
                    for o in objs:
                        o['id'] = o.get('id') or next_id()
                    units.append(((o_at, index + k / 10), objs))
                restored[0] += 1
                return
            if s:
                report.add('A shape edited since this converter wrote it was read from its codes, not restored')

        parsed = parse_zigzag_id(raw_id)
        own_main = settings_of(parsed['main'])
        own_stroke = settings_of(parsed['stroke'])
        main_s = _merge(group_main, own_main)
        stroke_ctx = _merge(group_stroke, own_stroke)
        inherited_main = {k for k in main_s if k not in own_main}
        fill_c = paint(st.get('fill', '#000000'), st.get('fill-opacity'))
        stroke_c = paint(st.get('stroke'), st.get('stroke-opacity'))
        if parse_number(st.get('opacity')) == 0:
            fill_c = stroke_c = None
        sw = st.get('stroke-width', '1')
        sw_num = parse_number(re.sub(r'[a-z%]+$', '', sw or '1'))
        sw_mm = (sw_num if sw_num is not None else 1.0) * mat_scale(m)
        if not has_settings(parsed) and not any(main_s.values()):
            report.add('A shape with no zigzag codes was converted as zigzag reads such a shape (fill, and its outline)')
        # (zigzag's own ids, tl-N, carry no name.)
        name = parsed['name'] if not raw_id.startswith('tl-') else ''
        name = name or 'Shape'
        try:
            subs = parse_path(d)
        except ConvertError as e:
            report.add(f'A shape was skipped: {e}')
            return
        rings = [subpath_to_ring(s, m, tol) for s in subs]
        rings = [r for r in rings if len(r[0]) >= 2]
        if not rings:
            return

        def note(part, role, k, n):
            x = {'id': raw_id, 'role': role, 'part': part}
            if n > 1:
                x['piece'] = k
                x['of'] = n
            if el.get('data-zigzag-prompt') is not None:
                x['prompt'] = el.get('data-zigzag-prompt')
            if header_raw:
                x['header'] = header_raw
            return note_out(x)

        made = []  # (order, objects)
        filled = False
        fill_rings = [(r[0], r[1]) for r in rings if len(r[0]) >= 3]
        if fill_c and fill_rings:
            filled = True
            kind = main_s.get('kind', 'fill')
            t = treatment_for(kind, 'fill', main_s, report)
            if t in AREA_TREATMENTS:
                pieces = [(fill_rings[o], [fill_rings[h] for h in hs], True) for o, hs in nest_rings(fill_rings)]
            else:
                pieces = [(r, [], True) for r in fill_rings]
            objs = []
            for k, (outer, holes, closed) in enumerate(pieces):
                o = _blank_object(next_id(), name if len(pieces) == 1 else f'{name} {k + 1}', t, closed,
                                  to_verts(*outer), [to_verts(*h) for h in holes], fill_c)
                apply_settings(o, kind, main_s, report, width_mm=None, inherited=inherited_main)
                o['x-zigzag'] = note('fill', 'main', k + 1, len(pieces))
                objs.append(o)
            _place_ends(objs, main_s, 'fill')
            made.append((parse_number(main_s.get('o')), objs))

        if stroke_c:
            base_s = {k: v for k, v in group_main.items() if k != 'kind'} if filled else main_s
            ss = _merge(base_s, stroke_ctx)
            width = parse_number(ss.get('w'))
            width = width if width is not None else sw_mm
            kind = ss.get('kind')
            if kind in (None, 'fill'):
                kind = 'satin' if width >= ZZ_SATIN_FROM_MM else 'run'
            elif kind in ('contour', 'applique'):
                kind = 'run'
            t = treatment_for(kind, 'stroke', ss, report)
            inherited_s = {k for k in ss if k not in (own_stroke if filled else _merge(own_main, own_stroke))}
            role = 'stroke' if filled else 'main'
            objs = []
            for k, (pts, sm, closed) in enumerate(rings):
                label = f'{name} outline' if filled else name
                o = _blank_object(next_id(), label if len(rings) == 1 else f'{label} {k + 1}', t, closed,
                                  to_verts(pts, sm), [], stroke_c)
                apply_settings(o, kind, ss, report, width_mm=width, inherited=inherited_s)
                o['x-zigzag'] = note('stroke', role, k + 1, len(rings))
                objs.append(o)
            _place_ends(objs, ss, 'stroke')
            order = parse_number(ss.get('o')) if filled else parse_number(main_s.get('o'))
            made.append((order, objs))

        for k, (order, objs) in enumerate(made):
            # zigzag (svg.rs) sorts by o=, stably, with no o= last: so what has
            # none sews after everything ordered, in document order, fill
            # before outline. (A filled shape's outline takes only stroke.o=.)
            units.append(((order if order is not None else math.inf, index + k / 10), objs))

    walk(root, base, {}, {}, {})

    units.sort(key=lambda u: u[0])
    objects = [o for _, objs in units for o in objs]
    if not objects:
        raise ConvertError('There are no shapes in this SVG to stitch.')

    # Placement. zigzag centres a design's bounds on the hoop when it opens
    # one (to the nearest 0.1mm), whatever its coordinates, and so does
    # Stitch Slop's Import; a file this converter wrote, or any design that
    # lies inside its viewBox, keeps its coordinates instead.
    xs = [v[0] for o in objects for v in o['verts']]
    ys = [v[1] for o in objects for v in o['verts']]
    if place == 'auto':
        inside = (min(xs) >= -0.5 and min(ys) >= -0.5
                  and max(xs) <= hoop['w'] + 0.5 and max(ys) <= hoop['h'] + 0.5)
        place = 'viewbox' if (own is not None or inside) else 'centre'
    if place == 'centre':
        cx, cy = round((min(xs) + max(xs)) / 2, 1), round((min(ys) + max(ys)) / 2, 1)
        dx, dy = hoop['w'] / 2 - cx, hoop['h'] / 2 - cy
        if abs(dx) > 1e-9 or abs(dy) > 1e-9:
            for o in objects:
                _shift(o, dx, dy)

    project = {
        'format': 'stitchslop-project', 'version': 3,
        'title': title or (own or {}).get('title') or _title_from(source_name),
        'fabricIndex': -1, 'currentThread': objects[0].get('threadRgb') or '#000000',
        'canvasColor': None, 'units': 'mm', 'hoop': hoop,
        'texts': [], 'designs': [], 'origins': [], 'groups': [], 'font': None,
        'travelPlanOptions': {'interleave': False}, 'sequence': None,
        'optOrder': [o['id'] for o in objects], 'objects': objects,
        'background': None, 'fonts': {},
    }
    if own:
        for k, v in own.items():
            if k not in ('objects', 'optOrder'):
                project[k] = v
        project['optOrder'] = [o['id'] for o in objects]
    # zigzag cuts fills away under the objects sewn over them (document
    # setting overlaps, on unless it says 0); in Stitch Slop that is each
    # tatami's removeOverlaps ("cut this fill away under fills sewn after it").
    if own is None and header.get('overlaps', '1') != '0':
        for o in objects:
            if o['treatment'] == 'tatami' and 'x-zigzag' in o:
                o['removeOverlaps'] = True
    if header:
        project['x-zigzag'] = {'header': header}
        for k in header:
            if k not in ('hoop', 'overlaps'):  # (those two are applied)
                report.add(f'zigzag document setting "{k}={header[k]}" has no project equivalent; kept in x-zigzag')

    summary = {
        'objects': len(objects),
        'byTreatment': _count(o['treatment'] for o in objects),
        'hoop': hoop,
        'restoredExactly': restored[0],
        'placement': place,
    }
    return project, summary, report


def _shift(o, dx, dy):
    mv = lambda v: [num(v[0] + dx), num(v[1] + dy)] + list(v[2:])
    o['verts'] = [mv(v) for v in o['verts']]
    o['holes'] = [[mv(v) for v in h] for h in o['holes']]
    for k in ('startAt', 'endAt', 'centerAt'):
        if o.get(k):
            o[k] = mv(o[k])


def _title_from(name):
    if not name:
        return 'Converted design'
    base = os.path.splitext(os.path.basename(name))[0]
    return base.replace('_', ' ').replace('-', ' ').strip().title() or 'Converted design'


def _count(items):
    out = {}
    for i in items:
        out[i] = out.get(i, 0) + 1
    return out


def _hash(d):
    return hashlib.sha1((d or '').encode('utf-8')).hexdigest()[:16]


# ======================================================== project -> SVG ====

def _catmull_path(verts, closed):
    """Vertices -> path data. Smooth points get a Catmull-Rom curve through
    them (an approximation of the app's own spline); sharp points are corners.
    A corner radius is drawn as a sharp corner."""
    pts = [(float(v[0]), float(v[1])) for v in verts]
    smooth = [bool(v[3]) if len(v) > 3 else False for v in verts]
    n = len(pts)
    if n == 0:
        return ''
    if n == 1:
        return f'M{fmt(pts[0][0])},{fmt(pts[0][1])}'

    def tangent(i):
        if not smooth[i]:
            return None
        if closed:
            a, b = pts[(i - 1) % n], pts[(i + 1) % n]
        else:
            if i == 0 or i == n - 1:
                return None
            a, b = pts[i - 1], pts[i + 1]
        return ((b[0] - a[0]) / 2, (b[1] - a[1]) / 2)

    parts = [f'M{fmt(pts[0][0])},{fmt(pts[0][1])}']
    count = n if closed else n - 1
    for i in range(count):
        j = (i + 1) % n
        p0, p1 = pts[i], pts[j]
        t0, t1 = tangent(i), tangent(j)
        if t0 is None and t1 is None:
            if not (closed and j == 0):
                parts.append(f'L{fmt(p1[0])},{fmt(p1[1])}')
            continue
        c1 = (p0[0] + t0[0] / 3, p0[1] + t0[1] / 3) if t0 else (p0[0] + (p1[0] - p0[0]) / 3, p0[1] + (p1[1] - p0[1]) / 3)
        c2 = (p1[0] - t1[0] / 3, p1[1] - t1[1] / 3) if t1 else (p1[0] - (p1[0] - p0[0]) / 3, p1[1] - (p1[1] - p0[1]) / 3)
        parts.append(f'C{fmt(c1[0])},{fmt(c1[1])} {fmt(c2[0])},{fmt(c2[1])} {fmt(p1[0])},{fmt(p1[1])}')
    if closed:
        parts.append('Z')
    return ' '.join(parts)


def _object_path(o, dx, dy):
    shift = lambda vs: [[v[0] + dx, v[1] + dy] + list(v[2:]) for v in vs]
    d = _catmull_path(shift(o.get('verts') or []), bool(o.get('closed')))
    for h in o.get('holes') or []:
        d += ' ' + _catmull_path(shift(h), True)
    return d


def zigzag_settings_for(o, report):
    """A Stitch Slop object -> (zigzag kind, settings with canonical keys,
    paint part 'fill' or 'stroke', stroke width). Only what the object sets
    explicitly is written; what has no zigzag code is reported (and travels
    exactly in data-stitchslop)."""
    t = o.get('treatment')
    p = o.get('params') or {}
    s = {}
    if t == 'tatami':
        kind, part = 'fill', 'fill'
    elif t in ('contour', 'meander'):
        kind, part = t, 'fill'
    elif t == 'satinArea':
        kind, part = 'satin', 'fill'
    elif t == 'satinStroke':
        kind, part = 'satin', 'stroke'
    elif t in ('run', 'bean'):
        kind, part = 'run', 'stroke'
    elif t == 'motif' and p.get('preset') == 'estitch':
        kind, part = 'blanket', 'stroke'
    elif t in ('fur',):
        kind, part = 'fill', 'fill'
        report.add(f'Stitch Slop "{t}" has no zigzag stitch type; it was written as a fill (exact in data-stitchslop)')
    elif t in ('satin', 'satinSlop', 'braid'):
        kind, part = 'satin', 'stroke'
        report.add(f'Stitch Slop "{t}" has no zigzag stitch type; it was written as a satin line (exact in data-stitchslop)')
    else:
        kind, part = 'run', 'stroke'
        report.add(f'Stitch Slop "{t}" has no zigzag stitch type; it was written as a run (exact in data-stitchslop)')
    s['kind'] = kind
    zz_treatment = {'fill': 'tatami', 'contour': 'contour', 'meander': 'meander', 'blanket': 'motif',
                    'run': 'bean' if t == 'bean' else 'run'}.get(kind)
    if kind == 'satin':
        zz_treatment = 'satinArea' if part == 'fill' else 'satinStroke'
    for key, target in NUMBER_KEYS.get(zz_treatment, {}).items():
        if target in p and key != 'r':
            s[key] = fmt(p[target])
    if t == 'bean':
        s['r'] = fmt(p.get('beanRepeats', 3))
    width = None
    if part == 'stroke':
        width = float(p.get('widthMm', 3)) if kind == 'satin' else (float(p['widthMm']) if 'widthMm' in p and kind == 'blanket' else 0.5)
        if kind == 'satin':
            s['w'] = fmt(width)
    ul = o.get('underlay')
    # An inset zigzag can say (ui=) is one shared by every layer that has one.
    insets = {L.get('insetMm') for L in ul or [] if L.get('type') in ('edgeRun', 'centerRun', 'zigzag')}
    plain = all(set(L) <= {'type', 'insetMm'} for L in ul or []) and len(insets) <= 1
    if ul == []:
        s['u'] = '0'
    elif isinstance(ul, list) and plain and kind == 'satin' and all(L['type'] in SS_UNDERLAY_TO_ZZ for L in ul):
        s['ul'] = '+'.join(SS_UNDERLAY_TO_ZZ[L['type']] for L in ul)
    elif isinstance(ul, list) and plain and kind == 'fill' and [L['type'] for L in ul] in (
            ['edgeRun'], ['tatami'], ['edgeRun', 'tatami']):
        s['fu'] = '+'.join({'edgeRun': 'walk', 'tatami': 'rows'}[L['type']] for L in ul)
    elif ul:
        report.add('An underlay zigzag cannot say (sizes, or layers its stitch type does not take) is not in the codes '
                   '(exact in data-stitchslop)')
        plain = False
    if ul and plain and insets - {None}:
        s['ui'] = fmt(next(iter(insets)))
    if o.get('visible') is False:
        s['hide'] = '1'
    if o.get('locked'):
        s['lock'] = '1'
    conn = o.get('connectors') or {}
    if conn.get('autoCutMm') == 0:
        s['trimbefore'] = '1'
    pts = [(v[0], v[1]) for v in o.get('verts') or []]
    for key, field in (('st', 'startAt'), ('en', 'endAt')):
        if o.get(field) and len(pts) >= 2:
            s[key] = fmt(_fraction_along(pts, bool(o.get('closed')), o[field]))
    used = set(NUMBER_KEYS.get(zz_treatment, {}).values()) | {'beanRepeats', 'widthMm', 'preset'}
    quiet = {'staggerRows', 'cornerAngleDeg', 'chordGapMm', 'minStitchMm', 'roundEnds', 'centerRingDiameterMm'}
    for k in sorted(set(p) - used - quiet):
        report.add(f'Stitch Slop setting "{k}" has no zigzag code (exact in data-stitchslop)')
    for k in sorted({k for k in conn if k != 'autoCutMm' or conn[k] != 0}):
        report.add(f'Stitch Slop connector setting "{k}" has no zigzag code (exact in data-stitchslop)')
    for k in ('fuzzRungs', 'blend'):
        if o.get(k):
            report.add(f'Stitch Slop "{k}" has no zigzag code (exact in data-stitchslop)')
    if o.get('angleLines'):
        report.add('Angle guides have no zigzag code (exact in data-stitchslop)')
    return kind, s, part, width


def _default_stroke_kind(width):
    return 'satin' if width is not None and width >= ZZ_SATIN_FROM_MM else 'run'


def _still_means(key, value, o, s_fresh):
    """Does the zigzag setting key=value, read forwards, give what object o
    has now? Then the way back keeps it as it was written (a=-18 stays
    a=-18, not a=162) and rewrites only what was edited in the app."""
    if key in ('s', 'l', 'w', 'pc'):
        a = parse_number(value)
        return key in s_fresh and a is not None and a == parse_number(s_fresh[key])
    p = o.get('params') or {}
    v = parse_number(value)
    if key == 'a':
        return v is not None and num(v % 180) == p.get('angleDeg')
    if key == 'r':
        if v is None:
            return False
        return o.get('treatment') == ('run' if v <= 1 else 'bean') and (v <= 1 or p.get('beanRepeats') == _bean_repeats(v))
    if key == 'u':
        off = value.lower() in ('0', 'off', 'no', 'false')
        return (o.get('underlay') == []) if off else (o.get('underlay') != [])
    if key == 'ul':
        layers = _underlay_layers(value)
        if layers is None:
            return True
        return o.get('underlay') == layers[:2] or (o.get('underlay') is None and 'ul' not in s_fresh)
    if key == 'fu':
        layers = _fill_underlay_layers(value)
        now = [{'type': L['type']} for L in o.get('underlay') or []] if o.get('underlay') is not None else None
        return layers is None or now == layers or (now is None and 'fu' not in s_fresh)
    if key == 'ui':
        return 'ui' in s_fresh and v is not None and v == parse_number(s_fresh['ui'])
    if key == 't':
        return hex_colour(value) == hex_colour(o.get('threadRgb'))
    if key in ('hide', 'lock', 'trimbefore'):
        return (value.lower() in ('1', 'on', 'yes', 'true')) == (s_fresh.get(key) == '1')
    if key in ('st', 'en'):
        return key in s_fresh and v is not None and abs(v - parse_number(s_fresh[key])) < 0.002
    return False


def merge_part(prev, s_fresh, o, order, default_kind, from_zigzag=True):
    """The tokens for one part on the way back: the original part's tokens,
    each kept while it still means the same, rewritten where the object was
    edited, dropped where the setting went back to inheriting; tokens this
    converter doesn't map (lean, cut, type=, txt=, …) kept as they were."""
    mapped = mapped_keys(o.get('treatment'))
    part = _new_part()
    placed = set()
    # The stitch type: the original word if it still gives this treatment.
    fresh_kind = s_fresh.get('kind')
    if prev['kind'] and prev['kind'] == fresh_kind:
        part['kind'], part['kind_token'] = prev['kind'], prev['kind_token']
    elif prev['kind'] and prev['kind'] == 'skip' and o.get('visible') is False:
        part['kind'], part['kind_token'] = 'skip', prev['kind_token']
        placed.add('hide')
    elif prev['kind'] or fresh_kind != default_kind or not from_zigzag:
        # (A design zigzag never saw says its stitch types outright.)
        part['kind'], part['kind_token'] = fresh_kind, fresh_kind
    placed.add('kind')
    for f in prev['flags']:
        low = f.lower()
        if low in mapped or low == 'trimbefore':
            if _still_means(low, '1', o, s_fresh):
                part['flags'].append(f)
            placed.add(low)
        else:
            part['flags'].append(f)
            placed.add(low)
    for k, v in prev['codes'].items():
        c = canon_key(k)
        if c == 'o':
            part['codes'][k] = str(order)
        elif c in mapped:
            if _still_means(c, v, o, s_fresh):
                part['codes'][k] = v
            elif c == 't':
                part['codes'][k] = (hex_colour(o.get('threadRgb')) or '#000000')[1:]
            elif c in s_fresh:
                part['codes'][k] = s_fresh[c] if c != 'trimbefore' else '1'
        else:
            part['codes'][k] = v
        placed.add(c)
    had_prev = bool(prev['kind'] or prev['codes'] or prev['flags'])
    for c, v in s_fresh.items():
        if c in placed or c == 'kind':
            continue
        if c == 'w' and had_prev:
            continue  # the width rides on stroke-width, and still does
        if c == 'a' and from_zigzag and parse_number(v) == ZZ_FILL_ANGLE:
            continue  # zigzag's own default: an id that never said it needn't
        if c == 'trimbefore':
            part['flags'].append('trimbefore')
        else:
            part['codes'][c] = v
    if order is not None and not any(canon_key(k) == 'o' for k in part['codes']):
        part['codes']['o'] = str(order)
    return part


def project_to_svg(project, *, stash=True):
    if not isinstance(project, dict) or project.get('format') != 'stitchslop-project':
        raise ConvertError('This is not a Stitch Slop project file (its "format" is not "stitchslop-project").')
    report = Report()
    hoop = project.get('hoop') or {'w': 100, 'h': 100}
    W, H = float(hoop.get('w', 100)), float(hoop.get('h', 100))
    dx, dy = -W / 2, -H / 2  # the hoop's centre is the SVG's origin, as zigzag's viewBox has it
    objects = project.get('objects') or []
    if project.get('texts'):
        report.add('Live lettering (texts) was not written: download the project from the app, which bakes it into shapes')
    if project.get('designs'):
        report.add('Placed library designs were not written; break them apart in the app first')

    zz = project.get('x-zigzag') or {}
    header = dict(zz.get('header') or {})
    if not header:  # the app drops the document's note; every object carries a copy
        carried = next((note_in(o)['header'] for o in objects if note_in(o).get('header')), None)
        header = parse_header(carried)
    header['hoop'] = f'{fmt(W)}x{fmt(H)}'

    root = ET.Element('svg', {
        'data-zigzag': format_header(header),
        'xmlns': SVG_NS,
        'width': f'{fmt(W)}mm', 'height': f'{fmt(H)}mm',
        'viewBox': f'{fmt(dx)} {fmt(dy)} {fmt(W)} {fmt(H)}',
    })
    if stash:
        doc = {k: v for k, v in project.items() if k not in ('objects', 'optOrder', 'x-zigzag')}
        root.set('data-stitchslop', json.dumps(doc, separators=(',', ':')))

    # Units: consecutive pieces of one zigzag element go back into one path,
    # and an outline (role "stroke") back onto its filled shape.
    units = []
    for o in objects:
        x = note_in(o)
        last = units[-1] if units else None
        if (last and x.get('id') and last['zid'] == x['id'] and last['role'] == x.get('role', 'main')
                and _same_stitching(last['objects'][0], o)):
            last['objects'].append(o)
            continue
        units.append({'zid': x.get('id'), 'role': x.get('role', 'main'), 'objects': [o], 'x': x})

    by_zid = {}
    order = 0
    paths = []
    for u in units:
        if u['role'] == 'stroke' and u['zid'] in by_zid and 'stroke' not in by_zid[u['zid']]:
            by_zid[u['zid']]['stroke'] = (u, order)
            order += 1
            continue
        u['o'] = order
        order += 1
        paths.append(u)
        if u['zid'] and u['role'] == 'main':
            by_zid[u['zid']] = u

    for u in paths:
        first = u['objects'][0]
        kind, s, part, width = zigzag_settings_for(first, report)
        if u['x'].get('part') in ('fill', 'stroke'):
            part = u['x']['part']  # paint it as zigzag had it
        prev = parse_zigzag_id(u['zid']) if u['zid'] else parse_zigzag_id('')
        name = prev['name'] or (re.sub(r'\s+\d+$', '', first.get('name') or '') if len(u['objects']) > 1
                                else first.get('name')) or kind
        default_kind = 'fill' if part == 'fill' else _default_stroke_kind(width)
        main = merge_part(prev['main'], s, first, u['o'], default_kind, bool(u['zid']))
        colour = hex_colour(first.get('threadRgb')) or '#000000'
        if part == 'fill':
            paint = {'fill': colour, 'stroke': 'none'}
        else:
            paint = {'fill': 'none', 'stroke': colour, 'stroke-width': fmt(width or 0.5),
                     'stroke-linecap': 'round', 'stroke-linejoin': 'round'}
        stroke_part = None
        stroke = u.get('stroke')
        if stroke:
            su, so = stroke
            skind, ss, _, swidth = zigzag_settings_for(su['objects'][0], report)
            stroke_part = merge_part(prev['stroke'], ss, su['objects'][0], so, _default_stroke_kind(swidth),
                                     bool(u['zid']))
            paint['stroke'] = hex_colour(su['objects'][0].get('threadRgb')) or colour
            paint['stroke-width'] = fmt(swidth or 0.5)
        elif part == 'fill' and prev['stroke']['kind']:
            # The outline was deleted in the app: say so to zigzag too.
            pass
        cid = make_zigzag_id(name, main, stroke_part, prev['extra'])
        d = ' '.join(_object_path(o, dx, dy) for o in u['objects'])
        attrs = {}
        if isinstance(u['x'].get('prompt'), str):
            attrs['data-zigzag-prompt'] = u['x']['prompt']
        attrs['id'] = cid
        attrs.update(paint)
        if len(u['objects']) > 1 or first.get('holes'):
            attrs['fill-rule'] = 'evenodd'
        attrs['d'] = d
        if stash:
            kept = [[u['o'], u['objects']]]
            if stroke:
                kept.append([stroke[1], stroke[0]['objects']])
            attrs['data-stitchslop'] = json.dumps({'id': cid, 'd': _hash(d), 'units': kept}, separators=(',', ':'))
        ET.SubElement(root, 'path', attrs)

    if hasattr(ET, 'indent'):  # Python 3.9+
        ET.indent(root)
    text = ET.tostring(root, encoding='unicode')
    summary = {'paths': len(paths), 'objects': len(objects), 'hoop': {'w': num(W), 'h': num(H)}, 'stash': stash}
    return text, summary, report


def _same_stitching(a, b):
    keys = ('treatment', 'threadRgb', 'params', 'underlay', 'visible', 'locked', 'connectors')
    return all(a.get(k) == b.get(k) for k in keys)


# ============================================================ thread lists ===
#
# The threads someone actually has, so a design is sewn in spools on the shelf.
# A thread list is JSON:
#
#   {"name": "Hackspace", "threads": [
#     {"no": "1394", "drawer": "bottom", "brother": "027"},
#     {"no": "0881", "drawer": "bottom", "hex": "#a8deeb", "note": "…"}, …]}
#
# A spool's colour is its `hex`, else its `brother` match's colour from the
# chart below. Spools with neither are listed but can't be matched yet.

# Brother Embroidery thread numbers, colours and names: zigzag's chart
# (src/formats/charts.rs BROTHER_NUMBERS, from Respira's BrotherColor.json,
# Apache-2.0, Copyright Jan-Henrik Bruhn) with the PEC palette's names.
BROTHER_THREADS = [
    ('001', '#f0f0f0', 'White'), ('843', '#efe3b9', 'Beige'), ('010', '#ffffb3', 'Cream Brown'),
    ('027', '#e3f35b', 'Fresh Green'), ('542', '#a8ddc4', 'Seacrest'), ('017', '#a8deeb', 'Light Blue'),
    ('804', '#b2afd4', 'Lavender'), ('124', '#fdd9de', 'Flesh Pink'), ('079', '#fcbbc4', 'Salmon Pink'),
    ('399', '#d8ccc6', 'Warm Gray'), ('307', '#fee3c5', 'Linen'), ('005', '#a8a8a8', 'Silver'),
    ('812', '#fff08d', 'Cream Yellow'), ('202', '#f0f970', 'Lemon Yellow'), ('502', '#9ed67d', 'Mint Green'),
    ('509', '#66ba49', 'Leaf Green'), ('019', '#2584bb', 'Sky Blue'), ('612', '#915fac', 'Lilac'),
    ('810', '#e49acb', 'Light Lilac'), ('085', '#f993bc', 'Pink'), ('086', '#f64a8a', 'Deep Rose'),
    ('348', '#d0a660', 'Khaki'), ('817', '#878787', 'Gray'), ('126', '#feb343', 'Pumpkin'),
    ('205', '#ffff00', 'Yellow'), ('513', '#70bc1f', 'Lime Green'), ('534', '#008777', 'Teal Green'),
    ('420', '#095ba6', 'Electric Blue'), ('607', '#686ab0', 'Wisteria Violet'), ('620', '#913697', 'Magenta'),
    ('807', '#f73866', 'Carmine'), ('339', '#d15400', 'Clay Brown'), ('328', '#ba9800', 'Brass'),
    ('704', '#4f5556', 'Pewter'), ('209', '#fe9e32', 'Tangerine'), ('206', '#ffd911', 'Harvest Gold'),
    ('515', '#2f7e20', 'Moss Green'), ('507', '#00673e', 'Emerald Green'), ('405', '#0a55a3', 'Blue'),
    ('070', '#4b6baf', 'Cornflower Blue'), ('869', '#770176', 'Royal Purple'), ('107', '#c70156', 'Dark Fuchsia'),
    ('030', '#fe370f', 'Vermilion'), ('330', '#7d6f00', 'Russet Brown'), ('707', '#293133', 'Dark Gray'),
    ('214', '#e8a900', 'Deep Gold'), ('208', '#feba35', 'Orange'), ('517', '#435607', 'Dark Olive'),
    ('415', '#134a46', 'Peacock Blue'), ('406', '#0b3d91', 'Ultramarine'), ('614', '#4e2990', 'Purple'),
    ('613', '#6a1c8a', 'Violet'), ('333', '#b54c64', 'Amber Red'), ('800', '#ed171f', 'Red'),
    ('337', '#d15c00', 'Reddish Brown'), ('900', '#000000', 'Black'), ('058', '#2a1301', 'Dark Brown'),
    ('323', '#b27624', 'Light Brown'), ('519', '#132b1a', 'Olive Green'), ('808', '#003822', 'Deep Green'),
    ('007', '#0e1f7c', 'Prussian Blue'),
]
BROTHER = {code: (hx, name) for code, hx, name in BROTHER_THREADS}

# How far (CIEDE2000) a design colour may be from a spool and still be sewn in
# it. Beyond this the colour is left alone and reported: no close spool.
THREAD_MATCH_MAX_DE = 12.0


def _lab(hx):
    h = hx.lstrip('#')
    rgb = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    x = (0.4124564 * lin[0] + 0.3575761 * lin[1] + 0.1804375 * lin[2]) / 0.95047
    y = 0.2126729 * lin[0] + 0.7151522 * lin[1] + 0.0721750 * lin[2]
    z = (0.0193339 * lin[0] + 0.1191920 * lin[1] + 0.9503041 * lin[2]) / 1.08883
    f = lambda t: t ** (1 / 3) if t > 216 / 24389 else (24389 / 27 * t + 16) / 116
    fx, fy, fz = f(x), f(y), f(z)
    return 116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz)


def delta_e2000(c1, c2):
    """CIEDE2000 between two hex colours (kL = kC = kH = 1), as zigzag uses."""
    return delta_e2000_lab(_lab(c1), _lab(c2))


def delta_e2000_lab(x, y):
    (l1, a1, b1), (l2, a2, b2) = x, y
    cm = (math.hypot(a1, b1) + math.hypot(a2, b2)) / 2
    g = 0.5 * (1 - math.sqrt(cm ** 7 / (cm ** 7 + 25 ** 7)))
    a1p, a2p = a1 * (1 + g), a2 * (1 + g)
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h = lambda b, a: 0.0 if a == 0 and b == 0 else math.degrees(math.atan2(b, a)) % 360
    h1p, h2p = h(b1, a1p), h(b2, a2p)
    dlp, dcp = l2 - l1, c2p - c1p
    dh = h2p - h1p
    if c1p * c2p == 0:
        dh = 0
    elif dh > 180:
        dh -= 360
    elif dh < -180:
        dh += 360
    dhp = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dh / 2))
    lpm, cpm = (l1 + l2) / 2, (c1p + c2p) / 2
    if c1p * c2p == 0:
        hpm = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hpm = (h1p + h2p) / 2
    else:
        hpm = (h1p + h2p + 360) / 2 if h1p + h2p < 360 else (h1p + h2p - 360) / 2
    t = (1 - 0.17 * math.cos(math.radians(hpm - 30)) + 0.24 * math.cos(math.radians(2 * hpm))
         + 0.32 * math.cos(math.radians(3 * hpm + 6)) - 0.20 * math.cos(math.radians(4 * hpm - 63)))
    dtheta = 30 * math.exp(-(((hpm - 275) / 25) ** 2))
    rc = 2 * math.sqrt(cpm ** 7 / (cpm ** 7 + 25 ** 7))
    sl = 1 + 0.015 * (lpm - 50) ** 2 / math.sqrt(20 + (lpm - 50) ** 2)
    sc, sh = 1 + 0.045 * cpm, 1 + 0.015 * cpm * t
    rt = -math.sin(math.radians(2 * dtheta)) * rc
    return math.sqrt((dlp / sl) ** 2 + (dcp / sc) ** 2 + (dhp / sh) ** 2 + rt * (dcp / sc) * (dhp / sh))


CONFIDENCE = ('low', 'medium', 'high')


def load_threads(path, min_confidence='medium'):
    """A thread list -> (name, [spool dicts with 'hex' resolved or None]).
    A spool may say how sure its colour is (`confidence`: high, medium or low;
    none means high, as checked by someone). One below min_confidence keeps
    its colour as `proposedHex` but isn't matched (`hex` None, `unconfirmed`)."""
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except ValueError as e:
        raise ConvertError(f'The thread list {path} is not valid JSON: {e}.') from e
    threads = data.get('threads') if isinstance(data, dict) else None
    if not isinstance(threads, list):
        raise ConvertError(f'The thread list {path} has no "threads" list.')
    out = []
    for t in threads:
        if not isinstance(t, dict) or not t.get('no'):
            raise ConvertError(f'Every thread in {path} needs a "no" (its colour number on the spool).')
        s = dict(t)
        s['no'] = str(s['no'])
        hx = hex_colour(s.get('hex'))
        if hx is None and s.get('brother'):
            b = BROTHER.get(str(s['brother']).zfill(3))
            if b is None:
                raise ConvertError(f'Thread {s["no"]}: Brother {s["brother"]} is not in the Brother chart.')
            hx = b[0]
            s['brotherName'] = b[1]
        conf = str(s.get('confidence') or 'high').lower()
        if conf not in CONFIDENCE:
            raise ConvertError(f'Thread {s["no"]}: confidence "{conf}" is not high, medium or low.')
        if hx and CONFIDENCE.index(conf) < CONFIDENCE.index(min_confidence):
            s['proposedHex'], hx, s['unconfirmed'] = hx, None, True
        s['hex'] = hx
        out.append(s)
    return data.get('name') or os.path.basename(path), out


def nearest_thread(hx, threads):
    """(spool, ΔE) of the spool nearest a colour, among those with a colour."""
    best = None
    for t in threads:
        if t['hex']:
            d = delta_e2000(hx, t['hex'])
            if best is None or d < best[1]:
                best = (t, d)
    return best


def _object_colours(o):
    """Every colour an object sews: its thread, and its gradient's stops."""
    out = [o.get('threadRgb')]
    for stop in ((o.get('params') or {}).get('gradient') or {}).get('stops') or []:
        out.append(stop.get('rgb'))
    return [hex_colour(c) for c in out if hex_colour(c)]


def match_threads(objects, threads, max_de=THREAD_MATCH_MAX_DE, apply=False):
    """Each design colour -> the nearest spool. With apply, colours within
    max_de become that spool's colour (thread and gradient stops alike), and
    the object notes which spool in `x-thread`. Returns the report rows."""
    usage = {}
    for o in objects:
        for c in _object_colours(o):
            usage[c] = usage.get(c, 0) + 1
    rows = []
    mapping = {}
    for c, n in sorted(usage.items(), key=lambda kv: -kv[1]):
        best = nearest_thread(c, threads)
        row = {'colour': c, 'objects': n}
        if best:
            t, d = best
            row.update({'no': t['no'], 'drawer': t.get('drawer'), 'threadHex': t['hex'], 'deltaE': round(d, 1),
                        'close': d <= max_de})
            if d <= max_de:
                mapping[c] = t
        rows.append(row)
    if apply:
        for o in objects:
            used = []
            c = hex_colour(o.get('threadRgb'))
            if c in mapping:
                o['threadRgb'] = mapping[c]['hex']
                used.append(mapping[c]['no'])
            for stop in ((o.get('params') or {}).get('gradient') or {}).get('stops') or []:
                c = hex_colour(stop.get('rgb'))
                if c in mapping:
                    stop['rgb'] = mapping[c]['hex']
                    used.append(mapping[c]['no'])
            if used:
                o['x-thread'] = {'no': list(dict.fromkeys(used))}
    return rows


def thread_summary(name, threads, rows=None, max_de=THREAD_MATCH_MAX_DE):
    out = {'threadList': name, 'spools': len(threads),
           'withoutColour': [t['no'] for t in threads if not t['hex'] and not t.get('unconfirmed')],
           'unconfirmed': [t['no'] for t in threads if t.get('unconfirmed')]}
    if rows is not None:
        out['colours'] = rows
        far = [r['colour'] for r in rows if not r.get('close')]
        out['noCloseSpool'] = far
        out['spoolsUsed'] = sorted({r['no'] for r in rows if r.get('close')})
        out['maxDeltaE'] = max_de
    return out


def _thread_warnings(report, rows, threads, max_de):
    missing = [t['no'] for t in threads if not t['hex'] and not t.get('unconfirmed')]
    unsure = [t['no'] for t in threads if t.get('unconfirmed')]
    if unsure:
        report.add(f'{len(unsure)} spools have only a guessed colour (below --min-confidence), so nothing was matched '
                   f'to them until someone confirms them: {", ".join(unsure)}')
    if missing:
        report.add(f'{len(missing)} spools in the thread list have no colour yet (give each a "brother" match or a "hex"), '
                   f'so nothing was matched to them: {", ".join(missing)}')
    for r in rows:
        if not r.get('close'):
            near = f'; nearest is {r["no"]} (deltaE {r["deltaE"]})' if r.get('no') else ''
            report.add(f'No spool within deltaE {max_de:g} of {r["colour"]} ({r["objects"]} objects){near}: left as it is')


# ================================================================ recolour ===
#
# A zigzag SVG with only its colours changed, to the spools of a thread list:
# every shape, id and setting stays as zigzag wrote it, byte for byte, except
# the paints (fill, stroke, gradient stops) and the thread codes in ids (t=,
# stroke.t=), which are how zigzag stores a thread colour.

_PAINT_ATTR = re.compile(r'(\s(?:fill|stroke|stop-color)\s*=\s*")(#[0-9a-fA-F]{6}|#[0-9a-fA-F]{3})(")')
_STYLE_ATTR = re.compile(r'(\sstyle\s*=\s*")([^"]*)(")')
_STYLE_PAINT = re.compile(r'((?:^|;)\s*(?:fill|stroke|stop-color)\s*:\s*)(#[0-9a-fA-F]{6}|#[0-9a-fA-F]{3})')
_ID_ATTR = re.compile(r'(\sid\s*=\s*")([^"]*)(")')
_ID_THREAD = re.compile(r'((?:^|[ _,;])(?:stroke\.)?t=)([0-9a-fA-F]{6})(?=$|[ _,;])')


def svg_colours(text):
    """Every colour a zigzag SVG sews, with how often: paints and t= codes."""
    seen = {}
    def note(c):
        c = hex_colour(c)
        if c:
            seen[c] = seen.get(c, 0) + 1
    for m in _PAINT_ATTR.finditer(text):
        note(m.group(2))
    for m in _STYLE_ATTR.finditer(text):
        for p in _STYLE_PAINT.finditer(m.group(2)):
            note(p.group(2))
    for m in _ID_ATTR.finditer(text):
        for t in _ID_THREAD.finditer(decode_illustrator_id(m.group(2))):
            note(t.group(2))
    return seen


_SHAPE_TAG = re.compile(r'<(?:path|rect|circle|ellipse|polygon|polyline|line)\b[^>]*>')


def _recolour_shapes(text, shapes, by_no):
    """Per shape: {zigzag name or id (any case): spool number}. The shape's
    fill (or its stroke, if it has no fill) and its own t= become the spool's."""
    want = {k.lower(): v for k, v in shapes.items()}
    # A name several shapes share is refused, with their ids to choose from.
    hits = {}
    for m in _SHAPE_TAG.finditer(text):
        idm = re.search(r'\sid\s*=\s*"([^"]*)"', m.group(0))
        if idm:
            raw = idm.group(1)
            key = raw.lower() if raw.lower() in want else parse_zigzag_id(raw)['name'].lower()
            if key in want:
                hits.setdefault(key, []).append(raw)
    for key, ids in hits.items():
        if len(ids) > 1:
            raise ConvertError(f'--shape {key}: {len(ids)} shapes have that name; give one of their ids instead: {", ".join(ids)}')
    done = {}
    def tag(m):
        t = m.group(0)
        idm = re.search(r'\sid\s*=\s*"([^"]*)"', t)
        if not idm:
            return t
        raw = idm.group(1)
        key = raw.lower() if raw.lower() in want else parse_zigzag_id(raw)['name'].lower()
        if key not in want:
            return t
        spool = by_no.get(want[key].lower())
        if spool is None or not spool['hex']:
            raise ConvertError(f'--shape {key}={want[key]}: there is no spool {want[key]} with a colour in the thread list.')
        hx = spool['hex']
        which = 'fill' if re.search(r'\sfill\s*=\s*"#', t) else 'stroke'
        t = re.sub(r'(\s' + which + r'\s*=\s*")#[0-9a-fA-F]{3,6}(")', lambda p: p.group(1) + hx + p.group(2), t)
        t = re.sub(r'((?:^|[ _,;])t=)[0-9a-fA-F]{6}(?=$|[ _,;"])', lambda p: p.group(1) + hx[1:], t)
        done[key] = done.get(key, 0) + 1
        return t
    text = _SHAPE_TAG.sub(tag, text)
    missing = [k for k in want if k not in done]
    if missing:
        raise ConvertError(f'--shape: no shape named {", ".join(missing)} in this SVG.')
    return text, done


def recolour_svg(text, threads, use=None, max_de=THREAD_MATCH_MAX_DE, shapes=None):
    """-> (new text, rows). `use` maps a design colour to a spool number, for
    the colours chosen by hand; the rest go to their nearest spool within
    max_de, or stay as they are. `shapes` then sets single shapes, by zigzag
    name or id, to a spool of their own."""
    by_no = {t['no'].lower(): t for t in threads}
    plan, rows = {}, []
    done = {}
    if shapes:  # first, while ids still read as written; their spool colours then map to themselves
        text, done = _recolour_shapes(text, shapes, by_no)
    for c, n in sorted(svg_colours(text).items(), key=lambda kv: -kv[1]):
        row = {'colour': c, 'uses': n}
        chosen = (use or {}).get(c)
        if chosen:
            t = by_no.get(chosen.lower())
            if t is None:
                raise ConvertError(f'--use {c}={chosen}: there is no spool {chosen} in the thread list.')
            if not t['hex']:
                raise ConvertError(f'--use {c}={chosen}: spool {chosen} has no colour yet.')
            plan[c] = t
            row.update(no=t['no'], drawer=t.get('drawer'), threadHex=t['hex'], deltaE=round(delta_e2000(c, t['hex']), 1), how='chosen')
        else:
            best = nearest_thread(c, threads)
            if best and best[1] <= max_de:
                plan[c] = best[0]
                row.update(no=best[0]['no'], drawer=best[0].get('drawer'), threadHex=best[0]['hex'], deltaE=round(best[1], 1), how='nearest')
            else:
                row.update(how='kept: no close spool', nearest=best[0]['no'] if best else None,
                           deltaE=round(best[1], 1) if best else None)
        rows.append(row)
    swap = lambda c: plan[hex_colour(c)]['hex'] if hex_colour(c) in plan else c
    text = _PAINT_ATTR.sub(lambda m: m.group(1) + swap(m.group(2)) + m.group(3), text)
    text = _STYLE_ATTR.sub(lambda m: m.group(1) + _STYLE_PAINT.sub(lambda p: p.group(1) + swap(p.group(2)), m.group(2)) + m.group(3), text)
    def fix_id(m):
        raw = m.group(2)
        if '_x' in raw and re.search(r'_x[0-9A-Fa-f]{2}_', raw):
            return m.group(0)  # (an Illustrator-escaped id: left as it is)
        return m.group(1) + _ID_THREAD.sub(lambda t: t.group(1) + swap('#' + t.group(2))[1:], raw) + m.group(3)
    text = _ID_ATTR.sub(fix_id, text)
    if shapes:
        spool_of = {k.lower(): v for k, v in shapes.items()}
        for name, n in done.items():
            no = spool_of[name]
            rows.append({'shape': name, 'elements': n, 'no': no, 'threadHex': by_no[no.lower()]['hex'], 'how': 'shape chosen'})
    return text, rows


# ===================================================================== CLI ===

def _write(path, text, overwrite):
    if os.path.exists(path) and not overwrite:
        raise ConvertError(f'{path} already exists. Pass --overwrite to replace it.')
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


def _default_out(src, ext):
    return os.path.splitext(src)[0] + ext


def _inspect(path):
    with open(path, encoding='utf-8') as f:
        root = ET.fromstring(f.read())
    kinds, codes, flags, plain = {}, {}, {}, 0
    for el in root.iter():
        if _local(el.tag) not in ('path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'g'):
            continue
        p = parse_zigzag_id(el.get('id'))
        if not has_settings(p):
            if _local(el.tag) != 'g':
                plain += 1
            continue
        for prefix, part in (('', p['main']), ('stroke.', p['stroke'])):
            if part['kind']:
                kinds[prefix + part['kind']] = kinds.get(prefix + part['kind'], 0) + 1
            for k, v in part['codes'].items():
                codes.setdefault(prefix + k, set()).add(v)
            for fl in part['flags']:
                flags[prefix + fl] = flags.get(prefix + fl, 0) + 1
    return {'ok': True, 'header': parse_header(root.get('data-zigzag')), 'kinds': kinds,
            'codes': {k: sorted(v)[:12] for k, v in codes.items()}, 'flags': flags,
            'shapesWithoutCodes': plain, 'hasStitchSlopStash': root.get('data-stitchslop') is not None}


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='zigzag_convert.py',
        description='Convert zigzag embroidery SVGs to Stitch Slop projects, and back. '
                    'Prints a JSON summary on stdout; exit 0 on success, 1 when the file cannot be converted.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('to-stitchslop', help='SVG (zigzag or plain) -> .stitchslop project')
    a.add_argument('svg')
    a.add_argument('-o', '--out', help='the .stitchslop to write (default: beside the SVG)')
    a.add_argument('--title', help='the project title (default: from the file name)')
    a.add_argument('--place', choices=('auto', 'centre', 'viewbox'), default='auto',
                   help='auto: keep coordinates inside the viewBox, else centre in the hoop as zigzag does')
    a.add_argument('--overwrite', action='store_true')
    b = sub.add_parser('to-svg', help='.stitchslop project -> zigzag SVG')
    b.add_argument('project')
    b.add_argument('-o', '--out', help='the .svg to write (default: beside the project)')
    b.add_argument('--no-stash', action='store_true',
                   help='leave out data-stitchslop, the exact objects for the way back')
    b.add_argument('--overwrite', action='store_true')
    c = sub.add_parser('inspect', help='list the zigzag codes and kinds in an SVG, without converting')
    c.add_argument('svg')
    t = sub.add_parser('threads', help='which spool of a thread list each colour of a design would sew in (changes nothing)')
    t.add_argument('list', help='the thread list (JSON)')
    t.add_argument('design', nargs='?', help='an SVG or .stitchslop; without one, the list itself is checked')
    rc = sub.add_parser('recolour', help='a zigzag SVG with only its colours changed, to the spools of a thread list')
    rc.add_argument('svg')
    rc.add_argument('--threads', metavar='LIST', required=True, help='the thread list (JSON)')
    rc.add_argument('--use', action='append', default=[], metavar='#RRGGBB=NO',
                    help='sew this design colour in this spool (repeat for more); the rest go to their nearest spool')
    rc.add_argument('--shape', action='append', default=[], metavar='NAME=NO',
                    help='sew one shape (by its zigzag name, e.g. "trace 8", or its id) in this spool; repeat for more')
    rc.add_argument('-o', '--out', help='the SVG to write (default: beside the input, -threads.svg)')
    rc.add_argument('--overwrite', action='store_true')
    rc.add_argument('--min-confidence', choices=CONFIDENCE, default='medium')
    rc.add_argument('--max-delta-e', type=float, default=THREAD_MATCH_MAX_DE)
    for p in (a, b, t):
        if p is not t:
            p.add_argument('--threads', metavar='LIST', help='sew in the spools of this thread list (JSON): each colour '
                           'becomes its nearest spool, unless none is within --max-delta-e')
        p.add_argument('--min-confidence', choices=CONFIDENCE, default='medium',
                       help='use only spools whose colour is at least this sure (default medium; spools without '
                            'a confidence count as high)')
        p.add_argument('--max-delta-e', type=float, default=THREAD_MATCH_MAX_DE,
                       help=f'how far (CIEDE2000) a colour may be from its spool (default {THREAD_MATCH_MAX_DE:g})')
    args = ap.parse_args(argv)

    try:
        if args.cmd == 'to-stitchslop':
            with open(args.svg, encoding='utf-8') as f:
                text = f.read()
            project, summary, report = svg_to_project(text, title=args.title, place=args.place, source_name=args.svg)
            if args.threads:
                name, threads = load_threads(args.threads, args.min_confidence)
                rows = match_threads(project['objects'], threads, args.max_delta_e, apply=True)
                _thread_warnings(report, rows, threads, args.max_delta_e)
                summary['threads'] = thread_summary(name, threads, rows, args.max_delta_e)
            out = args.out or _default_out(args.svg, '.stitchslop')
            _write(out, json.dumps(project, separators=(',', ':')), args.overwrite)
            result = {'ok': True, 'wrote': os.path.abspath(out), **summary, 'warnings': report.lines()}
        elif args.cmd == 'to-svg':
            with open(args.project, encoding='utf-8') as f:
                try:
                    project = json.load(f)
                except ValueError as e:
                    raise ConvertError(f'This project file is not valid JSON: {e}.') from e
            thread_rows = None
            if args.threads:
                name, threads = load_threads(args.threads, args.min_confidence)
                thread_rows = match_threads(project.get('objects') or [], threads, args.max_delta_e, apply=True)
            text, summary, report = project_to_svg(project, stash=not args.no_stash)
            if args.threads:
                _thread_warnings(report, thread_rows, threads, args.max_delta_e)
                summary['threads'] = thread_summary(name, threads, thread_rows, args.max_delta_e)
            out = args.out or _default_out(args.project, '.svg')
            _write(out, text, args.overwrite)
            result = {'ok': True, 'wrote': os.path.abspath(out), **summary, 'warnings': report.lines()}
        elif args.cmd == 'recolour':
            use = {}
            for u in args.use:
                c, _, no = u.partition('=')
                if not hex_colour(c) or not no:
                    raise ConvertError(f'--use {u}: give it as #rrggbb=spool number.')
                use[hex_colour(c)] = no.strip()
            name, threads = load_threads(args.threads, args.min_confidence)
            with open(args.svg, encoding='utf-8') as f:
                text = f.read()
            shapes = {}
            for u in args.shape:
                nm, _, no = u.rpartition('=')
                if not nm or not no:
                    raise ConvertError(f'--shape {u}: give it as shape name=spool number.')
                shapes[nm.strip()] = no.strip()
            new, rows = recolour_svg(text, threads, use, args.max_delta_e, shapes)
            out = args.out or os.path.splitext(args.svg)[0] + '-threads.svg'
            _write(out, new, args.overwrite)
            result = {'ok': True, 'wrote': os.path.abspath(out), 'threadList': name, 'colours': rows,
                      'spoolsUsed': sorted({r['no'] for r in rows if r.get('threadHex')}),
                      'kept': [r['colour'] for r in rows if not r.get('threadHex')]}
        elif args.cmd == 'threads':
            name, threads = load_threads(args.list, args.min_confidence)
            rows = None
            if args.design:
                with open(args.design, encoding='utf-8') as f:
                    text = f.read()
                if args.design.lower().endswith('.svg'):
                    objects = svg_to_project(text, source_name=args.design)[0]['objects']
                else:
                    try:
                        objects = json.loads(text).get('objects') or []
                    except ValueError as e:
                        raise ConvertError(f'This project file is not valid JSON: {e}.') from e
                rows = match_threads(objects, threads, args.max_delta_e)
            result = {'ok': True, **thread_summary(name, threads, rows, args.max_delta_e),
                      'resolved': [{k: s.get(k) for k in ('no', 'drawer', 'hex', 'brother', 'brotherName', 'note')
                                    if s.get(k) is not None} for s in threads]}
        else:
            result = _inspect(args.svg)
    except (OSError, ConvertError, ET.ParseError) as e:
        print(json.dumps({'ok': False, 'error': str(e)}, indent=2))
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
