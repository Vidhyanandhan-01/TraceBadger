"""Measures the jig STLs calib.py makes (holes, counterbores, pocket size/centre/depth, engraved lines,
watertight) for several sets of readings.  Usage:  py -I tools\verify_jig_stl.py . 75 40"""
import sys, struct, numpy as np
sys.path.insert(0, sys.argv[1]); from ece453lab import calib as C

def load(b):
    n = struct.unpack('<I', b[80:84])[0]
    r = np.frombuffer(b[84:84+50*n], dtype=[('n','<f4',3),('v','<f4',(3,3)),('a','<u2')])
    return r['v'].astype(float)

def watertight(T):
    from collections import Counter
    e = Counter()
    for t in np.round(T, 4):
        for i in range(3):
            a, b = tuple(t[i]), tuple(t[(i+1)%3]); e[(a,b)] += 1
    return all(e[(b,a)] == c for (a,b), c in e.items())

def section(T, z):
    segs = []
    for t in T:
        d = t[:,2] - z
        if (d > 0).all() or (d < 0).all(): continue
        p = []
        for i in range(3):
            a, b = t[i], t[(i+1)%3]
            if (d[i] > 0) != (d[(i+1)%3] > 0) and d[i] != d[(i+1)%3]:
                s = d[i] / (d[i] - d[(i+1)%3]); p.append(a[:2] + s*(b[:2]-a[:2]))
        if len(p) == 2: segs.append(p)
    return np.array(segs)

def hits(S, axis, c):
    """crossings of the line (y=c if axis=0, x=c if axis=1) with the section, sorted along the other axis"""
    o, k = 1-axis, axis
    out = []
    for a, b in S:
        if (a[o]-c)*(b[o]-c) < 0:
            s = (c-a[o])/(b[o]-a[o]); out.append(a[k]+s*(b[k]-a[k]))
    return np.sort(out)

def zhits(T, x, y):
    out = []
    for t in T:
        a, b, c = t[:,:2]; v0, v1, v2 = b-a, c-a, np.array([x,y])-a
        d = v0[0]*v1[1]-v0[1]*v1[0]
        if abs(d) < 1e-12: continue
        u = (v2[0]*v1[1]-v2[1]*v1[0])/d; w = (v0[0]*v2[1]-v0[1]*v2[0])/d
        if u >= -1e-9 and w >= -1e-9 and u+w <= 1+1e-9: out.append(t[0,2]+u*(t[1,2]-t[0,2])+w*(t[2,2]-t[0,2]))
    return sorted(set(np.round(out, 3)))

def measure(jig, v):
    a, name, data, man = C.jig_stl(v, jig)
    T = load(data); is75 = jig == '75'
    pcx, pcy = a['cx'], a['cy'] + (0 if is75 else 20)
    r = dict(name=name, tris=len(T), watertight=watertight(T), cx=a['cx'], cy=a['cy'])
    V = T.reshape(-1,3); r['bbox'] = (V.min(0).round(3).tolist(), V.max(0).round(3).tolist())
    # bolt holes at z=1 (below the counterbore), counterbores at z=3
    S1, S3 = section(T, 1.0), section(T, 3.0)
    hd, cbd = [], []
    for sx in (-1, 1):
        for sy in (-1, 1):
            hx, hy = sx*62.5, sy*62.5
            for S_, lim, out in ((S1, 4, hd), (S3, 6, cbd)):
                P = S_.reshape(-1,2); d = np.hypot(P[:,0]-hx, P[:,1]-hy); d = d[d < lim]
                out.append(2*d.max()); r.setdefault('round', []).append(round(float(d.max()-d.min()),4))
    r['hole_d'] = [round(x,3) for x in hd]; r['cb_d'] = [round(x,3) for x in cbd]
    # pocket at z=3.5, measured on lines clear of the notches (y offset) and pry slot (x offset)
    S = section(T, 3.5)
    off = 20 if is75 else 35
    hx = hits(S, 0, pcy + (15 if is75 else 25)); hx = hx[np.abs(hx - pcx) < 40]
    hy = hits(S, 1, pcx + 12); hy = hy[np.abs(hy - pcy) < 60]
    xl, xr = hx[hx < pcx].max(), hx[hx > pcx].min(); yf, yb = hy[hy < pcy].max(), hy[hy > pcy].min()
    r['pocket'] = (round(xr-xl,3), round(yb-yf,3)); r['pocket_ctr'] = (round((xl+xr)/2,3), round((yf+yb)/2,3))
    r['floor_z'] = zhits(T, pcx+12, pcy+15)
    # field-centre engraving lines (75 x 75): vertical line at x=cx, horizontal at y=cy, 0.8 wide, 0.6 deep
    S = section(T, 3.7)
    if is75:
        h = hits(S, 0, pcy + 50); h = h[np.abs(h - a['cx']) < 1]; r['vline_x'] = round(h.mean(),3) if len(h)==2 else h
        h = hits(S, 1, pcx + 60); h = h[np.abs(h - a['cy']) < 1]; r['hline_y'] = round(h.mean(),3) if len(h)==2 else h
    else:
        h = hits(S, 0, -45); h = h[np.abs(h - a['cx']) < 1]; r['vline_x'] = round(h.mean(),3) if len(h)==2 else h
        h = hits(S, 1, 75); h = h[np.abs(h - a['cy']) < 1]; r['hline_y'] = round(h.mean(),3) if len(h)==2 else h
    return r

if __name__ == "__main__":
  pass
def main():
    D = C.DEFAULT
    def shift(v, dL=0, dR=0, dF=0, dB=0):
        return [[x+dL for x in v[0]], [x+dR for x in v[1]], [x+dF for x in v[2]], [x+dB for x in v[3]]]
    cases = [('27 Nov readings', D), ('line 1 mm further right (L+1, R-1)', shift(D, 1, -1)),
             ('line 1 mm further back (F+1, B-1)', shift(D, 0, 0, 1, -1)),
             ('centred (all 45)', [[45]*3]*4), ('2 mm left, 1.5 mm front', shift([[45]*3]*4, -2, 2, -1.5, 1.5))]
    for jig in sys.argv[2:]:
        print('=====', jig)
        for lab, v in cases:
            r = measure(jig, v); print('--', lab, '| centre', round(r['cx'],3), round(r['cy'],3), '| pocket', r['pocket'], 'at', r['pocket_ctr'], '| lines', r['vline_x'], r['hline_y'], '| floor', r['floor_z'][-1], '| holes', r['hole_d'][0], '| watertight', r['watertight'])
if __name__ == "__main__": main()
