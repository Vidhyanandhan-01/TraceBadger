"""
Jig calibrator: 12 vernier readings from calibration plate v4/v5 (same body) -> laser field centre -> jig STL.

A port of the verified v1 page's calibrator. Geometry uses manifold3d (the same library the
page runs), so the STLs match the v7 jigs (75 x 75: v8b tolerances, 0.1 mm pocket clearance;
both jigs: 5.12 mm bolt holes).
Readings are the distance from the centre of the laser line to the plate's outer edge, mm.
Order per side as on the page: Left [front, middle, back], Right [back, middle, front],
Front [right, middle, left], Back [left, middle, right].
"""
import json
import math
import os
import struct

SIDES = [("Left", ("front", "middle", "back")), ("Right", ("back", "middle", "front")),
         ("Front", ("right", "middle", "left")), ("Back", ("left", "middle", "right"))]
DEFAULT = [[48.12, 47.91, 48.01], [41.65, 41.63, 42.03], [45.80, 45.85, 45.91], [44.00, 43.98, 43.76]]  # 27 Nov 2026
K = dict(T=4, HOLE=5.12, CB=11 * 5 / 6, CBD=2, P=62.5, CLR75=0.1, CLR40=0.2, DEP=1.4, REL=1.2, FIN=10, PRYW=10, PRYL=6, MW=0.8,
         MD=0.6, FS=70, FW=0.6, FX=4, LY=-63)
_TXT = None


def _text():
    global _TXT
    if _TXT is None:
        with open(os.path.join(os.path.dirname(__file__), "text_polys.json")) as f:
            _TXT = json.load(f)
    return _TXT


def analyse(v):
    """v: 4 lists of 3 readings. Returns the centre, size, shape and the same checks as the page."""
    ok = all(isinstance(n, (int, float)) and 20 < n < 70 for r in v for n in r)
    out = dict(ok=ok, checks=[], blocked=True)
    if not ok:
        out["checks"].append(("x", "Fill in all 12 readings (each between 20 and 70 mm)."))
        return out
    av = [sum(r) / 3 for r in v]
    L, R, F, B = av
    cx, cy = (L - R) / 2, (F - B) / 2
    w, h = 160 - L - R, 160 - F - B
    wF, wB = 160 - v[0][0] - v[1][2], 160 - v[0][2] - v[1][0]
    hL, hR = 160 - v[2][2] - v[3][0], 160 - v[2][0] - v[3][2]
    rot = math.degrees(math.atan2(((v[2][0] - v[2][2]) + (v[3][0] - v[3][2])) / 2, 70))
    spread = [max(r) - min(r) for r in v]
    out.update(av=av, cx=cx, cy=cy, w=w, h=h, wF=wF, wB=wB, hL=hL, hR=hR, rot=rot, spread=spread)
    C = out["checks"]
    names = ["left", "right", "front", "back"]
    big = [(s, names[i]) for i, s in enumerate(spread) if s > 0.6]
    C.append(("w", "Readings on the " + ", ".join(f"{n} ({s:.2f} mm apart)" for s, n in big) + " side vary a lot. Remeasure those points.")
             if big else ("ok", f"The three readings on each side agree (largest spread {max(spread):.2f} mm)."))
    size_ok = 69 < w < 71.5 and 69 < h < 71.5
    C.append(("ok", f"Square measures {w:.2f} x {h:.2f} mm, close to 70 x 70.") if size_ok else
             ("x", f"Square measures {w:.2f} x {h:.2f} mm, far from 70 x 70. Check each reading is laser line to plate edge."))
    C.append(("ok", f"Rotation {abs(rot):.2f}°, no correction needed.") if abs(rot) < 0.3 else
             ("w", f"Rotation about {rot:.2f}°. The jig is not rotated to match; check the plate was seated square."))
    C.append(("ok", f"Out of square: {abs(wF - wB):.2f} mm front/back, {abs(hL - hR):.2f} mm left/right (galvo distortion, fine).")
             if abs(wF - wB) < 0.8 and abs(hL - hR) < 0.8 else
             ("w", f"Field is noticeably out of square ({abs(wF - wB):.2f} / {abs(hL - hR):.2f} mm). Consider a galvo calibration."))
    if abs(cx) > 8 or abs(cy) > 8:
        C.append(("w", "Offset over 8 mm. Check the plate was bolted with BACK toward the column and each side was entered in the right row."))
    out["blocked"] = not size_ok
    return out


# ----------------------------------------------------------------- geometry (2D, mm, origin = bolt-hole centre, +X right, +Y back)
def parts(jig, cx, cy):
    import manifold3d as m

    CS = m.CrossSection
    rect = lambda w, h, x, y: CS.square([w, h], True).translate([x, y])  # noqa: E731
    circ = lambda r, x, y: CS.circle(r, 64).translate([x, y])  # noqa: E731
    union = lambda xs: CS.batch_boolean(list(xs), m.OpType.Add)  # noqa: E731
    T = _text()
    txt = lambda k, x, y: CS(T[k], m.FillRule.EvenOdd).translate([x, y])  # noqa: E731
    is75 = jig == "75"
    pw, ph, poy = 160, (160 if is75 else 172), (0 if is75 else 6)
    clr = K["CLR75"] if is75 else K["CLR40"]  # total, both sides (75 x 75 = v8b)
    px, py = (75 if is75 else 40) + clr, (75 if is75 else 100) + clr
    pcx, pcy = cx, (cy if is75 else cy + 20)
    plate = CS.batch_hull([circ(4, a * (pw / 2 - 4), poy + b * (ph / 2 - 4)) for a, b in [(-1, -1), (1, -1), (1, 1), (-1, 1)]])
    holes = [circ(K["HOLE"] / 2, a * K["P"], b * K["P"]) for a in (-1, 1) for b in (-1, 1)]
    cbs = [circ(K["CB"] / 2, a * K["P"], b * K["P"]) for a in (-1, 1) for b in (-1, 1)]
    pocket = union([rect(px, py, pcx, pcy)] + [circ(K["REL"], pcx + a * px / 2, pcy + b * py / 2) for a in (-1, 1) for b in (-1, 1)])
    notch = union([circ(K["FIN"], pcx + a * px / 2, pcy) for a in (-1, 1)])
    L2 = K["PRYL"] + 2
    pry = rect(K["PRYW"], L2, pcx, pcy + py / 2 - 2 + L2 / 2) if is75 else rect(K["PRYW"], L2, pcx, pcy - py / 2 - K["PRYL"] + L2 / 2)
    ax, ay = (0, 69) if is75 else (47, 30)
    eng = [CS([[[0, 6], [-4, 0], [-1.2, 0], [-1.2, -6], [1.2, -6], [1.2, 0], [4, 0]]]).translate([ax, ay]), txt("back", ax + 6, ay - 1),
           txt("lab75" if is75 else "labflip", 0, K["LY"])]
    if is75:
        eng.append(rect(162, K["MW"], cx, cy))
        eng.append(rect(K["MW"], 162, cx, 0) - union([rect(4, 10, cx, K["LY"]), rect(4, 16, cx, 69)]))
        m0 = px / 2 + K["REL"] + 0.8
        for s1 in (-1, 1):
            for s2 in (-1, 1):
                eng += [rect(K["FW"], 7, cx + s1 * K["FS"] / 2, cy + s2 * (m0 + 3.5)), rect(7, K["FW"], cx + s2 * (m0 + 3.5), cy + s1 * K["FS"] / 2)]
    else:
        eng.append(rect(162, K["MW"], 0, cy) - rect(px + 2 * K["FIN"] + 2, 4, cx, cy))
        eng.append(rect(K["MW"], 174, cx, 0) - union([rect(4, 10, cx, K["LY"]), rect(4, 14, cx, pcy + py / 2 + 11),
                                                     rect(4, 8, cx, pcy - py / 2 - K["PRYL"] - 7)]))
        for s in (-1, 1):
            eng += [rect(K["FS"] + 2 * K["FX"], K["FW"], cx, cy + s * K["FS"] / 2), rect(K["FW"], K["FS"] + 2 * K["FX"], cx + s * K["FS"] / 2, cy)]
        eng += [txt("passA", cx, pcy + py / 2 + 8), txt("passB", cx, pcy - py / 2 - K["PRYL"] - 7), txt("tb", cx, pcy + py / 2 + 14)]
    return dict(plate=plate, holes=holes, cbs=cbs, pocket=pocket, notch=notch, pry=pry, eng=union(eng),
                pcx=pcx, pcy=pcy, px=px, py=py, pw=pw, ph=ph, poy=poy, ax=ax, ay=ay)


def clearance(g):
    """Area (mm²) where the pocket, notches or pry slot would hit the counterbores, plate edge or labels. 0 = clear."""
    import manifold3d as m

    CS = m.CrossSection
    union = lambda xs: CS.batch_boolean(list(xs), m.OpType.Add)  # noqa: E731
    cut = union([g["pocket"], g["notch"], g["pry"]])
    keep = union([c.offset(2, m.JoinType.Round, 2, 64) for c in g["cbs"]] +
                 [g["plate"] - g["plate"].offset(-3, m.JoinType.Round, 2, 64),
                  CS.square([70, 12], True).translate([0, K["LY"]]), CS.square([30, 14], True).translate([g["ax"] + 10, g["ay"]])])
    return (cut ^ keep).area()


def solid(g):
    import manifold3d as m

    CS = m.CrossSection
    union = lambda xs: CS.batch_boolean(list(xs), m.OpType.Add)  # noqa: E731
    ex = lambda cs, z0, h: cs.extrude(h).translate([0, 0, z0])  # noqa: E731
    cuts = [ex(union(g["holes"]), -1, K["T"] + 2), ex(union(g["cbs"]), K["T"] - K["CBD"], K["CBD"] + 1),
            ex(g["pocket"], K["T"] - K["DEP"], K["DEP"] + 1), ex(g["notch"], 1, K["T"]), ex(g["pry"], 1, K["T"]),
            ex(g["eng"], K["T"] - K["MD"], K["MD"] + 1)]
    return ex(g["plate"], 0, K["T"]) - m.Manifold.batch_boolean(cuts, m.OpType.Add)


def stl_bytes(man):
    import numpy as np

    mesh = man.to_mesh()
    V = np.asarray(mesh.vert_properties, dtype=np.float64)[:, :3]
    Tr = np.asarray(mesh.tri_verts, dtype=np.int64)
    p = V[Tr]  # (n, 3, 3)
    n = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    ln = np.linalg.norm(n, axis=1, keepdims=True)
    ln[ln == 0] = 1
    rec = np.zeros(len(Tr), dtype=[("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")])
    rec["n"], rec["v"] = n / ln, p
    return bytes(80) + struct.pack("<I", len(Tr)) + rec.tobytes()


def jig_stl(readings, jig):
    """Full pipeline: readings -> (analysis, filename, stl bytes). Raises ValueError when the checks block it."""
    a = analyse(readings)
    if not a["ok"] or a["blocked"]:
        bad = [t for k, t in a["checks"] if k == "x"]
        raise ValueError(bad[0] if bad else "readings rejected")
    g = parts(jig, a["cx"], a["cy"])
    if clearance(g) > 0.01:
        raise ValueError("At this offset the pocket would run into the bolt counterbores, the plate edge or the labels.")
    man = solid(g)
    name = f"omnix_pcb_jig_{'75x75' if jig == '75' else '40x100_flip'}_x{a['cx']:.2f}_y{a['cy']:.2f}.stl"
    return a, name, stl_bytes(man), man
