"""
Gerber -> 70 x 70 lens-field burn images.

A line-for-line port of the verified v1 web page engine. Drawing uses Skia, the same
2D library Chrome's canvas uses, so the images match the page pixel for pixel.
Coordinates are millimetres; images are black = burn, white = leave.
"""
import math
import os
import re

import numpy as np

FIELD = 70.0
SEAL = 0.5   # mm; clearance gaps up to twice this wide do not let the laser area leak out
OVER = 10.0  # boards up to 80 x 80 mm are centred; their border falls outside the field
ROLES = ("top", "bottom", "topmask", "bottommask", "outline")  # one file each


# ----------------------------------------------------------------- helpers
def _rot(x, y, deg):
    if not deg:
        return [x, y]
    a = deg * math.pi / 180
    c, s = math.cos(a), math.sin(a)
    return [x * c - y * s, x * s + y * c]


def _hull(p):
    p = sorted(p, key=lambda q: (q[0], q[1]))
    if len(p) < 3:
        return p

    def cr(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lo, up = [], []
    for q in p:
        while len(lo) > 1 and cr(lo[-2], lo[-1], q) <= 0:
            lo.pop()
        lo.append(q)
    for q in reversed(p):
        while len(up) > 1 and cr(up[-2], up[-1], q) <= 0:
            up.pop()
        up.append(q)
    up.pop()
    lo.pop()
    return lo + up


def _eval(e, v):
    e = re.sub(r"\s+", "", e).replace("x", "*").replace("X", "*")
    i = [0]

    def atom():
        if i[0] < len(e) and e[i[0]] == "(":
            i[0] += 1
            r = add()
            i[0] += 1
            return r
        if i[0] < len(e) and e[i[0]] == "-":
            i[0] += 1
            return -atom()
        if i[0] < len(e) and e[i[0]] == "+":
            i[0] += 1
            return atom()
        if i[0] < len(e) and e[i[0]] == "$":
            i[0] += 1
            m = re.match(r"\d+", e[i[0]:])
            i[0] += len(m.group(0))
            return v.get(int(m.group(0)), 0)
        m = re.match(r"(\d+\.?\d*|\.\d+)", e[i[0]:])
        if not m:
            raise ValueError(f'expression "{e}"')
        i[0] += len(m.group(0))
        return float(m.group(0))

    def mul():
        r = atom()
        while i[0] < len(e) and e[i[0]] in "*/":
            o = e[i[0]]
            i[0] += 1
            b = atom()
            r = r * b if o == "*" else r / b
        return r

    def add():
        r = mul()
        while i[0] < len(e) and e[i[0]] in "+-":
            o = e[i[0]]
            i[0] += 1
            b = mul()
            r = r + b if o == "+" else r - b
        return r

    return add()


def _circle_pts(x, y, r, n=28):
    return [[x + r * math.cos(k / n * 2 * math.pi), y + r * math.sin(k / n * 2 * math.pi)] for k in range(n)]


def _std_aperture(t, a, u):
    P = [float(x) for x in a]
    sh = []
    if t == "C":
        sh.append(dict(k="c", x=0, y=0, r=P[0] * u / 2, on=1))
    elif t == "R":
        w, h = P[0] * u / 2, P[1] * u / 2
        sh.append(dict(k="p", pts=[[-w, -h], [w, -h], [w, h], [-w, h]], on=1))
    elif t == "O":
        w, h = P[0] * u, P[1] * u
        r = min(w, h) / 2
        dx, dy = w / 2 - r, h / 2 - r
        pts = []
        for k in range(13):
            a_ = -math.pi / 2 + k / 12 * math.pi
            pts.append([dx + r * math.cos(a_), r * math.sin(a_)] if w >= h else [r * math.sin(a_), dy + r * math.cos(a_)])
        for k in range(13):
            a_ = math.pi / 2 + k / 12 * math.pi
            pts.append([-dx + r * math.cos(a_), r * math.sin(a_)] if w >= h else [r * math.sin(a_), -dy + r * math.cos(a_)])
        sh.append(dict(k="p", pts=pts, on=1))
    elif t == "P":
        r, n, ro = P[0] * u / 2, int(P[1]), (P[2] if len(P) > 2 else 0)
        sh.append(dict(k="p", pts=[[r * math.cos((ro + k * 360 / n) * math.pi / 180),
                                    r * math.sin((ro + k * 360 / n) * math.pi / 180)] for k in range(n)], on=1))
    hi = {"C": 1, "R": 2, "O": 2, "P": 3}.get(t)
    if hi is not None and len(P) > hi and P[hi] > 0:
        sh.append(dict(k="c", x=0, y=0, r=P[hi] * u / 2, on=0))
    return dict(std=t, dia=P[0] * u if t == "C" else 0, sh=sh)


def _macro_aperture(body, params, u, warn):
    v = {i + 1: float(p) for i, p in enumerate(params)}
    sh = []
    for st in body:
        st = st.strip()
        if not st or st[0] == "0":
            continue
        m = re.match(r"^\$(\d+)=(.*)$", st)
        if m:
            v[int(m.group(1))] = _eval(m.group(2), v)
            continue
        f = st.split(",")
        code = int(float(f[0]))
        a = [_eval(x, v) for x in f[1:]]
        g = lambda i, d=0: a[i] if i < len(a) else d  # noqa: E731
        if code == 1:
            x, y = _rot(g(2) * u, g(3) * u, g(4))
            sh.append(dict(k="c", x=x, y=y, r=g(1) * u / 2, on=g(0)))
        elif code in (20, 2):
            w, sx, sy, ex, ey = g(1) * u / 2, g(2) * u, g(3) * u, g(4) * u, g(5) * u
            L = math.hypot(ex - sx, ey - sy) or 1
            nx, ny = -(ey - sy) / L * w, (ex - sx) / L * w
            sh.append(dict(k="p", pts=[_rot(p[0], p[1], g(6)) for p in
                                       [[sx + nx, sy + ny], [ex + nx, ey + ny], [ex - nx, ey - ny], [sx - nx, sy - ny]]], on=g(0)))
        elif code == 21:
            w, h, x, y = g(1) * u / 2, g(2) * u / 2, g(3) * u, g(4) * u
            sh.append(dict(k="p", pts=[_rot(p[0], p[1], g(5)) for p in
                                       [[x - w, y - h], [x + w, y - h], [x + w, y + h], [x - w, y + h]]], on=g(0)))
        elif code == 22:
            w, h, x, y = g(1) * u, g(2) * u, g(3) * u, g(4) * u
            sh.append(dict(k="p", pts=[_rot(p[0], p[1], g(5)) for p in [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]], on=g(0)))
        elif code == 4:
            n = int(g(1))
            pts = [[g(2 + 2 * k) * u, g(3 + 2 * k) * u] for k in range(n + 1)]
            ro = g(4 + 2 * n)
            sh.append(dict(k="p", pts=[_rot(p[0], p[1], ro) for p in pts], on=g(0)))
        elif code == 5:
            n, cx, cy, r, ro = int(g(1)), g(2) * u, g(3) * u, g(4) * u / 2, g(5)
            sh.append(dict(k="p", pts=[_rot(cx + r * math.cos(k / n * 2 * math.pi), cy + r * math.sin(k / n * 2 * math.pi), ro)
                                       for k in range(n)], on=g(0)))
        elif code == 6:
            x, y = _rot(g(0) * u, g(1) * u, g(8))
            sh.append(dict(k="c", x=x, y=y, r=g(2) * u / 2, on=1))
            warn("Moiré aperture drawn as a plain circle.")
        elif code == 7:
            x, y = _rot(g(0) * u, g(1) * u, g(5))
            sh += [dict(k="c", x=x, y=y, r=g(2) * u / 2, on=1), dict(k="c", x=x, y=y, r=g(3) * u / 2, on=0)]
            warn("Thermal pads drawn as rings without spokes.")
        else:
            warn(f"Unknown macro primitive {code} skipped.")
    return dict(std="M", dia=0, sh=sh)


def _ap_extent(ap):
    m = 0
    for s in ap["sh"]:
        if not s["on"]:
            continue
        if s["k"] == "c":
            m = max(m, math.hypot(s["x"], s["y"]) + s["r"])
        else:
            for p in s["pts"]:
                m = max(m, math.hypot(p[0], p[1]))
    return m


def _ap_outline(ap):
    pts = []
    for s in ap["sh"]:
        if not s["on"]:
            continue
        pts += _circle_pts(s["x"], s["y"], s["r"], 20) if s["k"] == "c" else s["pts"]
    return _hull(pts)


# ----------------------------------------------------------------- parser
def parse_gerber(text):
    W = []

    def warn(m):
        if m not in W:
            W.append(m)

    st_ = dict(fmt=dict(i=3, d=6, z="L"), u=1.0, ap=None, interp=1, multi=True, region=False, pol="D", x=0.0, y=0.0, lastD=1)
    aps, macros, prims = {}, {}, []
    contours, cur = [], None

    def num(s):
        u = st_["u"]
        if "." in s:
            return float(s) * u
        g = 1
        if s[0] == "-":
            g, s = -1, s[1:]
        elif s[0] == "+":
            s = s[1:]
        f = st_["fmt"]
        if f["z"] == "T":
            s = s.ljust(f["i"] + f["d"], "0")
        return g * int(s) / 10 ** f["d"] * u

    def arc_pts(x0, y0, x1, y1, I, J, cw):
        multi = st_["multi"]
        if multi:
            cx, cy = x0 + I, y0 + J
        else:
            best = None
            for sx in (1, -1):
                for sy in (1, -1):
                    c = [x0 + sx * abs(I), y0 + sy * abs(J)]
                    e = abs(math.hypot(x0 - c[0], y0 - c[1]) - math.hypot(x1 - c[0], y1 - c[1]))
                    sw = math.atan2(y1 - c[1], x1 - c[0]) - math.atan2(y0 - c[1], x0 - c[0])
                    if cw:
                        sw = -sw
                    sw = math.fmod(sw + 4 * math.pi, 2 * math.pi)
                    if sw <= math.pi / 2 + 1e-6 and (best is None or e < best[0]):
                        best = (e, c)
            cx, cy = (best[1] if best else [x0 + I, y0 + J])
        r = math.hypot(x0 - cx, y0 - cy)
        a0, a1 = math.atan2(y0 - cy, x0 - cx), math.atan2(y1 - cy, x1 - cx)
        sw = a1 - a0
        moved = abs(x1 - x0) + abs(y1 - y0) > 1e-9
        if cw:
            while sw >= -1e-9:
                sw -= 2 * math.pi
            if moved and sw < -2 * math.pi + 1e-9:
                sw += 2 * math.pi
        else:
            while sw <= 1e-9:
                sw += 2 * math.pi
            if moved and sw > 2 * math.pi - 1e-9:
                sw -= 2 * math.pi
        if not multi and not moved:
            sw = 0
        step = 2 * math.acos(max(-1, 1 - 0.002 / r)) if r > 0.003 else math.pi / 4
        n = min(720, max(2, math.ceil(abs(sw) / step)))
        p = [[cx + r * math.cos(a0 + sw * k / n), cy + r * math.sin(a0 + sw * k / n)] for k in range(1, n + 1)]
        p[-1] = [x1, y1]
        return p

    def close_contour():
        nonlocal cur
        if cur and len(cur) > 2:
            contours.append(cur)
        cur = None

    T, i = text, 0
    while i < len(T):
        c = T[i]
        if c in " \n\r\t":
            i += 1
            continue
        if c == "%":
            j = T.find("%", i + 1)
            if j < 0:
                break
            blk = T[i + 1:j].replace("\r", "").replace("\n", "")
            i = j + 1
            st = [s for s in blk.split("*") if s]
            if not st:
                continue
            h = st[0]
            if h.startswith("FS"):
                m = re.match(r"FS([LTD]?)([AI]?)X(\d)(\d)Y(\d)(\d)", h)
                if m:
                    st_["fmt"] = dict(z="T" if m.group(1) == "T" else "L", i=int(m.group(3)), d=int(m.group(4)))
                    if m.group(2) == "I":
                        warn("Incremental coordinates are not supported.")
            elif h.startswith("MO"):
                st_["u"] = 25.4 if h[2:4] == "IN" else 1.0
            elif h.startswith("AM"):
                macros[h[2:]] = st[1:]
            elif h.startswith("AD"):
                m = re.match(r"^ADD(\d+)([^,]+)(?:,(.*))?$", h)
                if m:
                    nm, par = m.group(2), (m.group(3).split("X") if m.group(3) else [])
                    try:
                        if len(nm) == 1 and nm in "CROP":
                            aps[int(m.group(1))] = _std_aperture(nm, par, st_["u"])
                        elif nm in macros:
                            aps[int(m.group(1))] = _macro_aperture(macros[nm], par, st_["u"], warn)
                        else:
                            warn(f"Missing aperture macro {nm}.")
                            aps[int(m.group(1))] = dict(std="C", dia=0, sh=[])
                    except Exception as e:  # noqa: BLE001
                        warn(f"Aperture D{m.group(1)}: {e}")
                        aps[int(m.group(1))] = dict(std="C", dia=0, sh=[])
            elif h.startswith("LP"):
                st_["pol"] = "C" if h[2] == "C" else "D"
            elif h.startswith("SR"):
                if not re.match(r"^SR(X1Y1)?(I0?\.?0*J0?\.?0*)?$", h) and h != "SR":
                    warn("Step-and-repeat blocks are drawn once only.")
            elif h.startswith("IPNEG"):
                warn("Negative image polarity (IPNEG) is ignored.")
            continue
        j = T.find("*", i)
        if j < 0:
            break
        w = re.sub(r"\s+", "", T[i:j])
        i = j + 1
        if not w:
            continue
        if re.match(r"^G0?4", w):
            continue
        if w in ("M02", "M00", "M30"):
            break
        for g in re.finditer(r"G(\d+)", w):
            n = int(g.group(1))
            if n in (1, 2, 3):
                st_["interp"] = n
            elif n == 74:
                st_["multi"] = False
            elif n == 75:
                st_["multi"] = True
            elif n == 36:
                st_["region"] = True
                contours = []
                cur = [[st_["x"], st_["y"]]]
            elif n == 37:
                close_contour()
                if contours:
                    prims.append(dict(t="r", c=contours, pol=st_["pol"]))
                contours = []
                st_["region"] = False
            elif n == 70:
                st_["u"] = 25.4
            elif n == 71:
                st_["u"] = 1.0
            elif n == 91:
                warn("Incremental mode (G91) is not supported.")
        dm = re.search(r"D(\d+)", re.sub(r"G\d+", "", w))
        co = {m.group(1): num(m.group(2)) for m in re.finditer(r"([XYIJ])([+-]?[\d.]+)", w)}
        d = int(dm.group(1)) if dm else None
        if d is not None and d >= 10:
            st_["ap"] = aps.get(d)
            if st_["ap"] is None:
                warn(f"Aperture D{d} used before it was defined.")
            continue
        has_xy = "X" in co or "Y" in co
        if d is None:
            if not has_xy:
                continue
            d = st_["lastD"]
        st_["lastD"] = d
        x, y = st_["x"], st_["y"]
        nx, ny = co.get("X", x), co.get("Y", y)
        ap = st_["ap"]
        if d == 1:
            pts = [[nx, ny]] if st_["interp"] == 1 else arc_pts(x, y, nx, ny, co.get("I", 0), co.get("J", 0), st_["interp"] == 2)
            if st_["region"]:
                if not cur:
                    cur = [[x, y]]
                cur += pts
            elif ap:
                prims.append(dict(t="d", ap=ap, p=[[x, y]] + pts, pol=st_["pol"]))
        elif d == 2:
            if st_["region"]:
                close_contour()
                cur = [[nx, ny]]
        elif d == 3:
            if ap:
                prims.append(dict(t="f", ap=ap, x=nx, y=ny, pol=st_["pol"]))
        st_["x"], st_["y"] = nx, ny
    return dict(prims=prims, warns=W)


def bounds(prims, centre_only):
    b = [math.inf, math.inf, -math.inf, -math.inf]

    def add(px, py, e):
        b[0], b[1] = min(b[0], px - e), min(b[1], py - e)
        b[2], b[3] = max(b[2], px + e), max(b[3], py + e)

    for p in prims:
        if p["t"] == "r":
            for c in p["c"]:
                for q in c:
                    add(q[0], q[1], 0)
        else:
            e = 0 if centre_only else _ap_extent(p["ap"])
            if p["t"] == "f":
                add(p["x"], p["y"], e)
            else:
                for q in p["p"]:
                    add(q[0], q[1], e)
    return b


# ----------------------------------------------------------------- files
def guess_role(name, text):
    n = name.lower()
    ext = n.rsplit(".", 1)[-1]
    if "%FS" not in text:
        return "ignore"
    ff = re.search(r"(?:%|G04 #@! )TF\.FileFunction,([^*]*)\*", text)
    if ff:
        f = ff.group(1).lower()
        if f.startswith("copper"):
            return "top" if "top" in f else "bottom" if "bot" in f else "ignore"
        if f.startswith("soldermask"):
            return "topmask" if "top" in f else "bottommask" if "bot" in f else "ignore"
        if f.startswith("profile"):
            return "outline"
        if f:
            return "ignore"
    if ext == "gtl" or re.search(r"f[._]cu", n):
        return "top"
    if ext == "gbl" or re.search(r"b[._]cu", n):
        return "bottom"
    if ext == "gts" or re.search(r"f[._]mask", n):
        return "topmask"
    if ext == "gbs" or re.search(r"b[._]mask", n):
        return "bottommask"
    if re.match(r"^(gko|gm\d*|gml)$", ext) or re.search(r"edge[._]cuts|outline|profile", n):
        return "outline"
    return "ignore"


class Board:
    """The set of Gerber files for one board, with the roles in ROLES."""

    def __init__(self):
        self.files = []  # dicts: name, text, role, parsed

    def load(self, paths):
        """Load files or a .zip; replaces what was loaded before (like a new drop on the page)."""
        import zipfile

        got = []
        for p in paths:
            if p.lower().endswith(".zip"):
                with zipfile.ZipFile(p) as z:
                    for n in z.namelist():
                        if not n.endswith("/") and not os.path.basename(n).startswith("."):
                            got.append((os.path.basename(n), z.read(n).decode("utf-8", "replace")))
            else:
                with open(p, "rb") as f:
                    got.append((os.path.basename(p), f.read().decode("utf-8", "replace")))
        self.files = []
        for name, text in got:
            self.files.append(dict(name=name, text=text, role=guess_role(name, text), parsed=None))
        for r in ROLES:
            c = [f for f in self.files if f["role"] == r]
            if r == "outline" and len(c) > 1:
                pri = lambda f: bool(re.search(r"\.gm$|gko|profile|edge", f["name"], re.I))  # noqa: E731
                c.sort(key=lambda f: not pri(f))
            for f in c[1:]:
                f["role"] = "ignore"
        for f in self.files:
            self._parse(f)
        return self

    def set_role(self, name, role):
        for f in self.files:
            if role in ROLES and f["role"] == role and f["name"] != name:
                f["role"] = "ignore"
        for f in self.files:
            if f["name"] == name:
                f["role"] = role
                self._parse(f)

    @staticmethod
    def _parse(f):
        if f["role"] == "ignore":
            f["parsed"] = None
            return
        try:
            f["parsed"] = parse_gerber(f["text"])
        except Exception as e:  # noqa: BLE001
            f["parsed"] = dict(prims=[], warns=[f"could not be read ({e})"])

    def pick(self, role):
        return [f for f in self.files if f["role"] == role and f["parsed"]]


# ----------------------------------------------------------------- rendering (Skia = Chrome canvas)
def _paint(canvas, prims):
    import skia

    fill = skia.Paint(AntiAlias=True, Color=skia.ColorBLACK)
    for p in prims:
        clear = p["pol"] == "C"
        if p["t"] == "r":
            fill.setBlendMode(skia.BlendMode.kDstOut if clear else skia.BlendMode.kSrcOver)
            for c in p["c"]:
                path = skia.Path()
                path.setFillType(skia.PathFillType.kEvenOdd)
                path.moveTo(*c[0])
                for q in c[1:]:
                    path.lineTo(*q)
                path.close()
                canvas.drawPath(path, fill)
            continue
        ap = p["ap"]
        if p["t"] == "f":
            for s in ap["sh"]:
                out = clear if s["on"] else True
                if not s["on"] and clear:
                    continue
                fill.setBlendMode(skia.BlendMode.kDstOut if out else skia.BlendMode.kSrcOver)
                path = skia.Path()
                if s["k"] == "c":
                    path.addCircle(p["x"] + s["x"], p["y"] + s["y"], s["r"])
                else:
                    path.moveTo(p["x"] + s["pts"][0][0], p["y"] + s["pts"][0][1])
                    for q in s["pts"]:
                        path.lineTo(p["x"] + q[0], p["y"] + q[1])
                    path.close()
                canvas.drawPath(path, fill)
            continue
        if ap["std"] == "C":
            st = skia.Paint(AntiAlias=True, Color=skia.ColorBLACK, Style=skia.Paint.kStroke_Style,
                            StrokeWidth=max(ap["dia"], 1e-4), StrokeCap=skia.Paint.kRound_Cap, StrokeJoin=skia.Paint.kRound_Join)
            st.setBlendMode(skia.BlendMode.kDstOut if clear else skia.BlendMode.kSrcOver)
            path = skia.Path()
            path.moveTo(*p["p"][0])
            for q in p["p"][1:]:
                path.lineTo(*q)
            if len(p["p"]) == 2 and p["p"][0] == p["p"][1]:
                path.lineTo(p["p"][0][0] + 1e-6, p["p"][0][1])
            canvas.drawPath(path, st)
        else:
            fill.setBlendMode(skia.BlendMode.kDstOut if clear else skia.BlendMode.kSrcOver)
            o = _ap_outline(ap)
            for k in range(1, len(p["p"])):
                a, b = p["p"][k - 1], p["p"][k]
                h = _hull([[q[0] + a[0], q[1] + a[1]] for q in o] + [[q[0] + b[0], q[1] + b[1]] for q in o])
                path = skia.Path()
                path.moveTo(*h[0])
                for q in h:
                    path.lineTo(*q)
                path.close()
                canvas.drawPath(path, fill)


def _render(prims, W, H, b, ppm, mirror, x0=0, y0=0):
    """Draw a layer on the board's pixel grid (W x H pixels starting at x0, y0). True = drawn."""
    import skia

    surf = skia.Surface(W, H)
    cv = surf.getCanvas()
    cv.clear(skia.ColorTRANSPARENT)
    cv.setMatrix(skia.Matrix.MakeAll(-ppm if mirror else ppm, 0, (b[2] * ppm if mirror else -b[0] * ppm) - x0,
                                     0, -ppm, b[3] * ppm - y0, 0, 0, 1))
    _paint(cv, prims)
    return surf.makeImageSnapshot().toarray()[:, :, 3] > 127


def _sqdist(mask, target):
    """Squared pixel distance to the nearest pixel where mask == target (exact, like the page's EDT)."""
    from scipy.ndimage import distance_transform_edt

    src = mask != target
    if not src.any():
        return np.zeros(mask.shape)
    if src.all():
        return np.full(mask.shape, 1e20)
    return np.rint(distance_transform_edt(src) ** 2)


def _grow(mask, n):
    """mask widened by n pixels in x and y."""
    from scipy.ndimage import maximum_filter1d

    m = mask.astype(np.uint8)
    for ax in (0, 1):
        m = maximum_filter1d(m, 2 * n + 1, axis=ax, mode="constant")
    return m > 0


def _region_at(sx, sy, cop, pads, ppm):
    """The enclosed area around a pixel, holes filled. pads: (x, y) pixels of the copper's pads."""
    from scipy.ndimage import find_objects, label

    H, W = cop.shape
    four = np.array([[0, 1, 0], [1, 1, 1], [0, 1, 0]])
    same = cop == cop[sy, sx]
    lab, _ = label(same, structure=four)
    R = lab == lab[sy, sx]
    if R[0, :].any() or R[-1, :].any() or R[:, 0].any() or R[:, -1].any():
        return None
    lab2, _ = label(~R, structure=four)
    edge = set(np.unique(np.concatenate([lab2[0, :], lab2[-1, :], lab2[:, 0], lab2[:, -1]]))) - {0}
    outside = np.isin(lab2, list(edge))
    keep = ~outside
    if cop[sy, sx]:
        # In a copper pour, a trace whose clearance runs into a label box (or any notch) is joined to the outside
        # by that gap, so the hole filling above misses it and all it surrounds. Add such traces back: copper with
        # a pad on it, within the pour's extent. Labels have no pads, so they stay out.
        ys, xs = np.flatnonzero(R.any(1)), np.flatnonzero(R.any(0))
        isl, _ = label(cop & ~keep, structure=four)
        box = find_objects(isl)
        ids = [i for i in {int(isl[y, x]) for x, y in pads if 0 <= y < H and 0 <= x < W} - {0}
               if box[i - 1][0].start >= ys[0] and box[i - 1][0].stop <= ys[-1] + 1
               and box[i - 1][1].start >= xs[0] and box[i - 1][1].stop <= xs[-1] + 1]
        if ids:
            tr, n = np.isin(isl, ids), round(SEAL * ppm)
            near = _grow(tr, n)                                     # the traces and their clearance
            solid = keep | tr | ~_grow(~_grow(keep | tr, n), n)     # gaps up to 2 x SEAL wide closed
            lab3, _ = label(~solid, structure=four)
            edge = set(np.unique(np.concatenate([lab3[0, :], lab3[-1, :], lab3[:, 0], lab3[:, -1]]))) - {0}
            keep = ~np.isin(lab3, list(edge)) | (near & ~cop)
    return dict(keep=keep, area=int(keep.sum()))


class Settings:
    def __init__(self, mode="iso", iso=0.40, offset=0.0, dpi=1200, area="region", crop=False, fit="field", rot180=True,
                 skip_thru=True):
        self.mode, self.iso, self.offset, self.dpi = mode, iso, offset, dpi
        self.area, self.crop, self.fit, self.rot180 = area, crop, fit, rot180
        self.skip_thru = skip_thru          # solder mask: leave through-holes and vias covered


def build(board, side, mirror, s, pick_pt=None, auto_cache=None):
    """Render one copper side. Returns dict like the page's build(): burn (bool HxW), cop, keep, dims, notes."""
    warns = []
    cu = (board.pick(side) or [None])[0]
    ol = (board.pick("outline") or [None])[0]
    if not cu:
        return dict(err=f"No {side} copper file.")
    if ol:
        b = bounds(ol["parsed"]["prims"], True)
    else:
        b = bounds(cu["parsed"]["prims"], False)
        b = [b[0] - 1, b[1] - 1, b[2] + 1, b[3] + 1]
        warns.append("No board outline file; the image is the copper area plus 1 mm. Add the outline (.GM, .GKO or .GM1) for an exact size.")
    bw, bh = b[2] - b[0], b[3] - b[1]
    if not (bw > 0 and bh > 0):
        return dict(err="Could not find the board size in these files.")
    dpi = s.dpi
    ppm = dpi / 25.4
    Wp, Hp = round(bw * ppm), round(bh * ppm)
    if Wp * Hp > 60e6 or max(Wp, Hp) > 20000:
        k = math.sqrt(60e6 / (Wp * Hp))
        dpi = math.floor(dpi * min(k, 20000 / max(Wp, Hp)))
        ppm = dpi / 25.4
        Wp, Hp = round(bw * ppm), round(bh * ppm)
        warns.append(f"Board is large; resolution reduced to {dpi} DPI.")
    cop = _render(cu["parsed"]["prims"], Wp, Hp, b, ppm, mirror)
    if s.offset > 0:
        cop = _sqdist(cop, True) <= (s.offset * ppm) ** 2
    elif s.offset < 0:
        cop = cop & (_sqdist(cop, False) > (-s.offset * ppm) ** 2)

    def to_px(p):
        return [math.floor(((b[2] - p[0]) if mirror else (p[0] - b[0])) * ppm), math.floor((b[3] - p[1]) * ppm)]

    def to_mm(x, y):
        return [b[2] - (x + .5) / ppm if mirror else b[0] + (x + .5) / ppm, b[3] - (y + .5) / ppm]

    # (ViaGrid's frame bars are flashed like pads, but are far longer)
    pads = [to_px((p["x"], p["y"])) for p in cu["parsed"]["prims"] if p["t"] == "f" and p["pol"] == "D" and _ap_extent(p["ap"]) < 15]
    keep, note, bad, auto = None, "", False, False
    if s.area == "region":
        if pick_pt is not None:
            sx, sy = to_px(pick_pt)
            if sx < 0 or sy < 0 or sx >= Wp or sy >= Hp:
                note, bad = "The clicked point is off the board; click again.", True
            else:
                r = _region_at(sx, sy, cop, pads, ppm)
                if r:
                    keep = r["keep"]
                else:
                    note, bad = "That area reaches the board edge, so it is not enclosed. Click inside a closed outline.", True
        else:
            cache = auto_cache if auto_cache is not None else {}
            if side not in cache:
                best = None
                for fx, fy in [(.5, .5), (.5, .35), (.5, .65), (.35, .5), (.65, .5), (.5, .2), (.5, .8)]:
                    sx, sy = math.floor(fx * Wp), math.floor(fy * Hp)
                    r = _region_at(sx, sy, cop, pads, ppm)
                    if not r:
                        continue
                    f = r["area"] / (Wp * Hp)
                    if f < .3 or f > .95:
                        continue
                    if best is None or r["area"] < best["area"]:
                        best = dict(keep=r["keep"], area=r["area"], pt=to_mm(sx, sy))
                    if fx == .5 and fy == .5:
                        break
                cache[side] = best["pt"] if best else None
                if best:
                    keep = best["keep"]
            elif cache[side]:
                sx, sy = to_px(cache[side])
                r = _region_at(sx, sy, cop, pads, ppm)
                if r:
                    keep = r["keep"]
            if keep is not None:
                auto, note = True, "Laser area picked automatically (inside the frame)."
            else:
                note = "No framed area found, so the whole board is used."
    if keep is not None:
        out = sum(0 <= x < Wp and 0 <= y < Hp and not keep[y, x] for x, y in pads)
        if out:
            warns.append(f"{out} pad{'s are' if out > 1 else ' is'} outside the laser area and will not be burned. "
                         "Click the board to choose another area, or use Whole board.")
    if s.mode == "pos":
        burn = cop.copy()
    elif s.mode == "ablate":
        burn = ~cop
    else:
        base = cop & keep if keep is not None else cop
        burn = (~cop) & (_sqdist(base, True) <= ((s.iso or 0.4) * ppm) ** 2)
    if keep is not None:
        burn &= keep
    y0, x0, y1, x1 = 0, 0, Hp - 1, Wp - 1
    if keep is not None and s.crop:
        ys, xs = np.nonzero(keep)
        if len(xs):
            y0, y1, x0, x1 = ys.min(), ys.max(), xs.min(), xs.max()
    burn = burn[y0:y1 + 1, x0:x1 + 1]
    Ho, Wo = burn.shape
    return dict(burn=burn, cop=cop[y0:y1 + 1, x0:x1 + 1], keep=None if keep is None else keep[y0:y1 + 1, x0:x1 + 1],
                nb=int(burn.sum()), note=note, bad=bad, auto=auto, warns=warns, nfeat=len(cu["parsed"]["prims"]),
                name=cu["name"], geo=dict(b=b, ppm=ppm, mirror=mirror, x0=x0, y0=y0, to_mm=lambda x, y: to_mm(x + x0, y + y0)),
                dims=dict(bw=Wo / ppm if Wo < Wp else bw, bh=Ho / ppm if Ho < Hp else bh, Wp=Wo, Hp=Ho, dpi=dpi, crop=Wo < Wp or Ho < Hp))


def _without_thru(prims, other):
    """Mask openings minus through-holes and vias: those have a pad of about the same size at the same spot on
    the other side's copper. The size check keeps an SMD pad that only has a small via in its centre."""
    pads = [(p["x"], p["y"], _ap_extent(p["ap"])) for p in other if p["t"] == "f"]

    def thru(p):
        if p["t"] != "f":
            return False
        e = _ap_extent(p["ap"])
        return any(abs(x - p["x"]) < .02 and abs(y - p["y"]) < .02 and e <= 1.1 * r + .15 for x, y, r in pads)

    return [p for p in prims if not thru(p)]


def _covers(p, b):
    """True when one drawn shape spans (nearly) the whole board b."""
    pts = _ap_outline(p["ap"]) if p["t"] == "f" else [q for c in p["c"] for q in c] if p["t"] == "r" else []
    return bool(pts) and all(max(q[i] for q in pts) - min(q[i] for q in pts) > .9 * (b[i + 2] - b[i]) for i in (0, 1))


def build_mask(board, side, r, skip_thru=False):
    """The solder-mask image for a copper side built by build(): same pixels, mirroring and laser area, so the
    two line up. Mask Gerbers are drawn as openings (Altium, KiCad), so what is drawn is what the laser removes.
    None when the side has no mask file."""
    mk = (board.pick(side + "mask") or [None])[0]
    if not mk:
        return None
    d, g, prims, warns = r["dims"], r["geo"], mk["parsed"]["prims"], list(r["warns"])
    pads = [p for p in prims if not _covers(p, g["b"])]
    if len(pads) < len(prims):      # a board-sized opening means "no solder mask"; burning it would lase the whole surface
        prims = pads
        warns.append("The solder-mask file has an opening the size of the whole board. It is ignored; only the pad openings are burned.")
    if skip_thru:
        other = board.pick("bottom" if side == "top" else "top")
        if other:
            prims = _without_thru(prims, other[0]["parsed"]["prims"])
        else:
            warns.append("Through-holes and vias can't be found without the other side's copper file, so they are not skipped.")
    burn = _render(prims, d["Wp"], d["Hp"], g["b"], g["ppm"], g["mirror"], g["x0"], g["y0"])
    if r["keep"] is not None:
        burn &= r["keep"]
    return {**r, "burn": burn, "nb": int(burn.sum()), "nfeat": len(prims), "warns": warns}


def mask_name(name):
    """Copper image name -> its solder-mask image's name ('x_top_field70_1200dpi.png' -> 'x_top_mask_field70_...').
    None when the name isn't a copper image's."""
    m = re.match(r"(.*_(?:top|bottom)(?:_mirrored)?)((?:_field70(?:_pass[AB])?)?(?:_rot180)?_\d+dpi\.png)$", name)
    return m and m.group(1) + "_mask" + m.group(2)


# ----------------------------------------------------------------- 70 x 70 field layout
def field_layout(bw, bh):
    if bw <= FIELD + OVER + .01 and bh <= FIELD + OVER + .01:
        return dict(split=False, x=(FIELD - bw) / 2, y=(FIELD - bh) / 2, over=bw > FIELD + .01 or bh > FIELD + .01)
    if bw <= FIELD + .01 and bh <= 2 * (FIELD - 10) + .01:
        return dict(split=True, x=(FIELD - bw) / 2, y=5, over=False)
    return None


def to_field(r, pas):
    d, ppm = r["dims"], r["geo"]["ppm"]
    L = field_layout(d["bw"], d["bh"])
    if not L:
        return dict(err=f"The board ({d['bw']:.1f} x {d['bh']:.1f} mm) is too big for the 70 mm field "
                        "(max 80 x 80 mm centred, or 70 x 120 mm in two passes).")
    Fp = round(FIELD * ppm)
    W, H = d["Wp"], d["Hp"]
    half = round(H / 2) if L["split"] else H
    B = L["split"] and pas == "B"
    sy = (0 if B else H - half) if L["split"] else 0
    sh = (half if B else H - half) if L["split"] else H
    hmm = sh / ppm
    dx, dy = round(L["x"] * ppm), round((FIELD - L["y"] - hmm) * ppm)
    src = r["burn"][sy:sy + sh, :]
    if B:
        src = src[::-1, ::-1]
    out = np.zeros((Fp, Fp), bool)
    ys0, xs0 = max(0, dy), max(0, dx)
    ys1, xs1 = min(Fp, dy + sh), min(Fp, dx + W)
    if ys1 > ys0 and xs1 > xs0:
        out[ys0:ys1, xs0:xs1] = src[ys0 - dy:ys1 - dy, xs0 - dx:xs1 - dx]
    def fmap(fx, fy):
        """field pixel -> board pixel (x, y) in r['burn'] coordinates, or None outside the board."""
        bx, by = fx - dx, fy - dy
        if bx < 0 or by < 0 or bx >= W or by >= sh:
            return None
        if B:
            bx, by = W - 1 - bx, sh - 1 - by
        return bx, by + sy

    return dict(out=out, split=L["split"], over=L["over"], Fp=Fp, map=fmap, place=[L["x"], L["x"] + d["bw"], L["y"], L["y"] + hmm])


# ----------------------------------------------------------------- outputs
def png_bytes(burn, dpi):
    """Black = burn, white = leave. RGBA, fully opaque, with the DPI stored in the file: the same
    format the v1 web page downloads (and that has been tested in ComMarker Studio)."""
    import io

    from PIL import Image

    v = np.where(burn, 0, 255).astype(np.uint8)
    im = Image.fromarray(np.dstack([v, v, v, np.full_like(v, 255)]), "RGBA")
    buf = io.BytesIO()
    im.save(buf, "PNG", dpi=(dpi, dpi))
    return buf.getvalue()


def side_images(board, s, auto_cache=None, picks=None):
    """All images the page's download would make: list of (filename, burn bool array, dpi)."""
    out = []
    picks = picks or {}
    for side, mir in (("top", False), ("bottom", True)):
        if not board.pick(side):
            continue
        r = build(board, side, mir, s, pick_pt=picks.get(side), auto_cache=auto_cache)
        if r.get("err"):
            raise ValueError(r["err"])
        dpi = r["dims"]["dpi"]
        base = re.sub(r"\.[^.]+$", "", r["name"]) + "_" + side + ("_mirrored" if mir else "")
        tail = ("_rot180" if s.rot180 else "") + f"_{dpi}dpi.png"
        mk = build_mask(board, side, r, s.skip_thru)
        L = field_layout(r["dims"]["bw"], r["dims"]["bh"])
        if s.fit == "field" and not L:
            raise ValueError(to_field(r, "A")["err"])
        for p in (("A", "B") if s.fit == "field" and L["split"] else ("A",)):
            mid = "" if s.fit != "field" else "_field70_pass" + p if L["split"] else "_field70"
            for x in (r, mk):
                if x:
                    img = to_field(x, p)["out"] if s.fit == "field" else x["burn"]
                    name = base + mid + tail
                    out.append((name if x is r else mask_name(name), img[::-1, ::-1] if s.rot180 else img, dpi))
    return out
