"""
The Python side of the v4 window. The interface (ui/index.html) calls these methods through
pywebview's js_api; every method takes and returns plain JSON values.

All the processing is the verified v3 code: gerber.py (images), calib.py (jig STL), laser.py (USB).
"""
import base64
import io
import json
import os
import re
import tempfile
import threading
import time
import types

import numpy as np
from PIL import Image

from . import calib as C
from . import gerber as G
from . import laser as LZ

CFG = os.path.join(os.path.expanduser("~"), ".ece453lab.json")
PREVIEW = 1100          # preview images are at most this many pixels across
SIDES = (("top", False), ("bottom", True))   # the bottom is always mirrored, as in the saved images
ROLE_NAMES = {"top": "Top copper", "bottom": "Bottom copper", "topmask": "Top solder mask",
              "bottommask": "Bottom solder mask", "outline": "Board outline", "ignore": "Ignore"}


def _num(v, default=None):
    try:
        return float(str(v).strip().replace(",", "."))
    except (TypeError, ValueError):
        return default


def _friendly(name):
    """'..._bottom_mirrored_mask_field70_passB_1200dpi.png' -> 'Bottom solder mask (mirrored) · pass B'."""
    m = re.search(r"_(top|bottom)(_mirrored)?(_mask)?(?:_field70(?:_pass([AB]))?)?(?:_rot180)?_\d+dpi\.png$", name)
    if not m:
        return name
    return (m.group(1).capitalize() + (" solder mask" if m.group(3) else " copper") + (" (mirrored)" if m.group(2) else "")
            + (f" · pass {m.group(4)}" if m.group(4) else ""))


def _is_mask(name):
    return bool(re.search(r"_(top|bottom)(_mirrored)?_mask_", name or ""))


def _data_url(img):
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=False, compress_level=3)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


class Dialogs:
    """File dialogs. The app replaces these with pywebview dialogs; tests replace them with fixed paths."""

    def folder(self):
        return None

    def save(self, name):
        return None

    def open(self, types, multiple=False):
        """types: ("Label (*.a;*.b)", ...). Returns a list of paths, empty when cancelled."""
        return []


GERBER_TYPES = ("Gerbers and zips (*.zip;*.gbr;*.gtl;*.gbl;*.gts;*.gbs;*.gko;*.gm;*.gm1;*.gm2;*.gml;*.ger;*.art;*.pho)",
                "All files (*.*)")


class Api:
    def __init__(self, dialogs=None):
        self._dialogs = dialogs or Dialogs()
        self._cfg = self._load_cfg()
        self._lock = threading.RLock()
        # gerber
        self._board, self._tmp = G.Board(), None
        self._settings = G.Settings()
        self._auto, self._picks, self._res, self._gen = {}, {}, {}, 0
        # laser
        self._log_lines, self._prog, self._running, self._state = [], 0.0, False, "Ready."
        self._abort_ev, self._extra_imgs = threading.Event(), {}
        self._usb = threading.Lock()        # one user of the laser's USB at a time (door poll vs jobs)
        self._door, self._alert = None, None
        from . import bsl
        bsl.STATUS_HOOK = self._on_status   # jobs report the door as they poll the laser

    # ------------------------------------------------------------------ Jig calibrator password
    # SHA-256 of the password, so the password itself is not in the source.
    _CALIB_PW_SHA256 = "44c8e743fb7e0165065c74b587340940840624bd21c711cddff551e653c61fa0"
    _calib_ok = False

    def calib_unlock(self, pw):
        """Unlock the Jig calibrator tab for this session. Returns True if the password is right."""
        import hashlib
        import hmac
        ok = hmac.compare_digest(hashlib.sha256(str(pw).encode("utf-8")).hexdigest(), self._CALIB_PW_SHA256)
        if ok:
            self._calib_ok = True
        else:
            time.sleep(0.5)                 # slow down guessing
        return ok

    def calib_unlocked(self):
        return self._calib_ok

    def _on_status(self, st):
        self._door = "open" if st[25] & 0x02 else "closed"

    # ------------------------------------------------------------------ config
    def _load_cfg(self):
        try:
            with open(CFG) as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return {}

    def _save_cfg(self):
        try:
            with open(CFG, "w") as f:
                json.dump(self._cfg, f, indent=1)
        except Exception:  # noqa: BLE001
            pass

    def get_config(self):
        return dict(calib=self._cfg.get("calib", dict(jig="75", readings=C.DEFAULT)),
                    laser=self._cfg.get("laser", {}), gerber=self._cfg.get("gerber", {}),
                    sides=[[s, list(p)] for s, p in C.SIDES], default_readings=C.DEFAULT)

    # ================================================================== Gerber
    def load_files(self, files):
        """files: [{name, b64}] from the file picker or a drop. Replaces what was loaded before."""
        with self._lock:
            if self._tmp:
                self._tmp.cleanup()
            self._tmp = tempfile.TemporaryDirectory(prefix="ece453_")
            paths = []
            for f in files:
                p = os.path.join(self._tmp.name, os.path.basename(f["name"]))
                with open(p, "wb") as fh:
                    fh.write(base64.b64decode(f["b64"]))
                paths.append(p)
            return self._load_paths(paths)

    def open_gerbers(self):
        """Native file dialog (an HTML file picker does nothing when the app runs as admin). None when cancelled."""
        paths = self._dialogs.open(GERBER_TYPES, multiple=True)
        if not paths:
            return None
        files = []
        for p in paths:
            with open(p, "rb") as fh:
                files.append(dict(name=os.path.basename(p), b64=base64.b64encode(fh.read()).decode()))
        return self.load_files(files)

    def _load_paths(self, paths):
        with self._lock:
            try:
                self._board = G.Board().load(paths)
            except Exception as e:  # noqa: BLE001
                self._board = G.Board()
                return dict(ok=False, err=f"Could not read the files: {e}", files=[])
            self._auto, self._picks = {}, {}
            return self._rebuild()

    def set_role(self, name, role):
        with self._lock:
            self._board.set_role(name, role)
            self._auto = {}
            return self._rebuild()

    def configure(self, s):
        """s: mode, iso, offset, dpi, area, fit, rot180 from the controls."""
        with self._lock:
            self._settings = G.Settings(mode=s.get("mode", "iso"), iso=_num(s.get("iso"), 0.4) or 0.4,
                                       offset=_num(s.get("offset"), 0.0) or 0.0, dpi=int(_num(s.get("dpi"), 1200)),
                                       area=s.get("area", "region"), fit=s.get("fit", "field"), rot180=bool(s.get("rot180", True)),
                                       skip_thru=bool(s.get("skip_thru", True)))
            self._cfg["gerber"] = dict(s)
            self._save_cfg()
            if not self._board.files:
                return self._summary()
            return self._rebuild()

    def _files(self):
        return [dict(name=f["name"], role=f["role"], label=ROLE_NAMES.get(f["role"], "Ignore"),
                     ok=bool(f["parsed"])) for f in self._board.files]

    def _summary(self):
        views = []
        for side, _ in SIDES:
            r = self._res.get(side)
            if r:
                views += [dict(side=side, pas=p) for p in r["passes"]]
        return dict(ok=True, gen=self._gen, files=self._files(), views=views,
                    sides=[s for s, _ in SIDES if s in self._res], errs={s: r["err"] for s, r in self._res.items() if r.get("err")})

    def _rebuild(self, only=None):
        self._gen += 1
        for side, mir in SIDES:
            if only and side != only:
                continue
            self._res.pop(side, None)
            if not self._board.pick(side):
                continue
            self._res[side] = self._build_side(side, mir)
        return self._summary()

    def _build_side(self, side, mir):
        s = self._settings
        r = G.build(self._board, side, mir, s, pick_pt=self._picks.get(side), auto_cache=self._auto)
        if r.get("err"):
            return dict(err=r["err"], passes=[])
        mk = G.build_mask(self._board, side, r, s.skip_thru)
        out = dict(r=r, mask=mk, err=None, passes=[], views={}, mviews={})
        if s.fit == "field":
            L = G.field_layout(r["dims"]["bw"], r["dims"]["bh"])
            if not L:
                return dict(err=G.to_field(r, "A")["err"], passes=[])
            passes = ["A", "B"] if L["split"] else ["-"]
        else:
            passes = ["-"]
        out["passes"] = passes
        for p in passes:
            out["views"][p] = self._view(r, side, p)
            if mk:
                out["mviews"][p] = self._view(mk, side, p)
        return out

    def _view(self, r, side, p):
        s = self._settings
        if s.fit == "field":
            pas = "A" if p == "-" else p
            f = G.to_field(r, pas)
            burn = f["out"]
            cop = G.to_field({**r, "burn": r["cop"]}, pas)["out"]
            board = G.to_field({**r, "burn": np.ones_like(r["burn"])}, pas)["out"]
            fmap, place, split, over = f["map"], f["place"], f["split"], f["over"]
        else:
            burn, cop, board = r["burn"], r["cop"], np.ones_like(r["burn"])
            fmap, place, split, over = None, None, False, False
        h, w = burn.shape
        # preview colours: grey = outside the board, white = left alone, copper = copper, black = burned
        rgb = np.empty((h, w, 3), np.uint8)
        rgb[:] = (205, 201, 197)
        rgb[board] = (255, 255, 255)
        rgb[cop & board] = (238, 186, 140)
        rgb[burn] = (24, 22, 22)
        # shown as the board sits in the machine (top of the picture = back, toward the column);
        # the saved files are rotated 180° for ComMarker Studio when that option is on
        k = min(1.0, PREVIEW / max(w, h))
        im = Image.fromarray(np.ascontiguousarray(rgb), "RGB")
        if k < 1:
            im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.BOX)
        d = r["dims"]
        warns = [w_ for f_ in self._board.files if f_["parsed"] for w_ in f_["parsed"].get("warns", [])] + list(r["warns"])
        if s.fit == "field":
            pl = [f"{v:.1f}" for v in place]
            if over:
                note = (f"Board centred on the field: its middle 70 × 70 mm fills the field and the "
                        f"{(max(d['bw'], d['bh']) - 70) / 2:.1f} mm border is outside it.")
                if burn.sum() < r["nb"]:
                    warns.append(f"{(r['nb'] - burn.sum()) / r['nb'] * 100:.1f}% of the burn area lies outside the 70 × 70 field and is cut off.")
            else:
                note = f"Board{' half ' + p if split else ''} sits at X {pl[0]}–{pl[1]}, Y {pl[2]}–{pl[3]} mm in the field."
        else:
            note = "Image is the board only (no field placement)."
        return dict(img=_data_url(im), w=w, h=h, fmap=fmap, rot=False,
                    info=dict(size=("70 × 70 field, " if s.fit == "field" else "") + f"board {d['bw']:.2f} × {d['bh']:.2f} mm",
                              px=f"{w} × {h} px @ {d['dpi']} DPI", burn=f"{burn.mean() * 100:.1f}%",
                              features=r["nfeat"], note=note + " " + r["note"], bad=bool(r["bad"]),
                              warns=list(dict.fromkeys(warns))))

    def view(self, side, pas, layer="copper"):
        with self._lock:
            r = self._res.get(side)
            if not r:
                return dict(ok=False, gen=self._gen, err=f"No {side} copper file." if self._board.files else "")
            if r.get("err"):
                return dict(ok=False, gen=self._gen, err=r["err"])
            if pas not in r["views"]:
                pas = r["passes"][0]
            mask = layer == "mask" and bool(r["mask"])
            v = r["mviews" if mask else "views"][pas]
            return dict(ok=True, gen=self._gen, side=side, pas=pas, layer="mask" if mask else "copper", passes=r["passes"], img=v["img"],
                        rot=v["rot"], pickable=self._settings.area == "region", **v["info"])

    def pick(self, side, pas, u, v):
        """u, v: click position as a fraction of the preview (0-1). Chooses the laser area under it."""
        with self._lock:
            r = self._res.get(side)
            if not r or r.get("err") or self._settings.area != "region":
                return dict(ok=False, changed=False)
            vw = r["views"].get(pas) or r["views"][r["passes"][0]]
            px, py = int(u * vw["w"]), int(v * vw["h"])
            if not (0 <= px < vw["w"] and 0 <= py < vw["h"]):
                return dict(ok=False, changed=False)
            if vw["rot"]:
                px, py = vw["w"] - 1 - px, vw["h"] - 1 - py
            if vw["fmap"]:
                bp = vw["fmap"](px, py)
                if bp is None:
                    return dict(ok=True, changed=False, msg="That point is outside the board.")
                px, py = bp
            self._picks[side] = r["r"]["geo"]["to_mm"](px, py)
            s = self._rebuild(only=side)
            return {**s, "changed": True}

    def _images(self, rot=None):
        """The images Save writes (same names and pixels as gerber.side_images), taken from the
        sides already built for the preview instead of rendering them again."""
        s = self._settings
        rot = s.rot180 if rot is None else rot
        out = []
        for side, mir in SIDES:
            if not self._board.pick(side):
                continue
            R = self._res.get(side)
            if not R or R.get("err"):
                raise ValueError(R["err"] if R else f"No {side} copper file.")
            r = R["r"]
            dpi = r["dims"]["dpi"]
            base = re.sub(r"\.[^.]+$", "", r["name"]) + "_" + side + ("_mirrored" if mir else "")
            tail = ("_rot180" if rot else "") + f"_{dpi}dpi.png"
            for p in R["passes"]:
                mid = "" if s.fit != "field" else "_field70" if p == "-" else "_field70_pass" + p
                for x in (r, R["mask"]):            # each copper image is followed by its solder-mask image
                    if x:
                        img = G.to_field(x, "A" if p == "-" else p)["out"] if s.fit == "field" else x["burn"]
                        name = base + mid + tail
                        out.append((name if x is r else G.mask_name(name), img[::-1, ::-1] if rot else img, dpi))
        return out

    def save_images(self):
        with self._lock:
            if not self._board.files:
                return dict(ok=False, msg="Open the Gerber files first.")
            try:
                out = self._images()
            except ValueError as e:
                return dict(ok=False, msg=str(e))
        folder = self._dialogs.folder()
        if not folder:
            return dict(ok=False, msg="")
        for name, img, dpi in out:
            with open(os.path.join(folder, name), "wb") as f:
                f.write(G.png_bytes(img, dpi))
        return dict(ok=True, folder=folder, names=[n for n, _, _ in out],
                    msg=f"Saved {len(out)} image{'s' if len(out) != 1 else ''} to {folder}")

    # ================================================================== Calibrator
    def calib(self, readings, jig):
        """readings: 4 x 3 values (numbers, strings or blanks). Returns the analysis, checks and the jig drawing."""
        v = [[_num(x) for x in row] for row in readings]
        a = C.analyse(v)
        avg = [(sum(row) / 3 if all(x is not None and 20 < x < 70 for x in row) else None) for row in v]
        out = dict(ok=a["ok"], avg=avg, checks=[list(c) for c in a["checks"]], blocked=True, jig=jig)
        if not a["ok"]:
            return out
        g = C.parts(jig, a["cx"], a["cy"])
        blocked = a["blocked"]
        if C.clearance(g) > 0.01:
            out["checks"].append(["x", "At this offset the pocket would run into the bolt counterbores, the plate edge or the labels. Check the readings."])
            blocked = True
        else:
            out["checks"].append(["ok", "Pocket clears the bolt holes, edges and labels."])
        import manifold3d as m

        U = lambda xs: m.CrossSection.batch_boolean(list(xs), m.OpType.Add)  # noqa: E731
        poly = lambda cs: [[[round(float(x), 3), round(float(y), 3)] for x, y in p] for p in cs.to_polygons()]  # noqa: E731
        out.update(blocked=blocked, cx=a["cx"], cy=a["cy"], w=a["w"], h=a["h"], av=a["av"], v=v,
                   jigdraw=dict(plate=poly(g["plate"] - U(g["holes"])), cbs=poly(U(g["cbs"])), cut=poly(U([g["notch"], g["pry"]])),
                                pocket=poly(g["pocket"]), eng=poly(g["eng"]), pw=g["pw"], ph=g["ph"], poy=g["poy"]))
        self._cfg["calib"] = dict(jig=jig, readings=v)
        self._save_cfg()
        return out

    def save_stl(self, readings, jig):
        v = [[_num(x) for x in row] for row in readings]
        try:
            a, name, data, man = C.jig_stl(v, jig)
        except ValueError as e:
            return dict(ok=False, msg=str(e))
        path = self._dialogs.save(name)
        if not path:
            return dict(ok=False, msg="")
        with open(path, "wb") as f:
            f.write(data)
        return dict(ok=True, path=path, msg=f"Saved {os.path.basename(path)} ({man.volume() / 1000:.2f} cm³, "
                                            f"{man.num_tri()} triangles). Pocket at {a['cx']:.2f} R, {a['cy']:.2f} back.")

    CAL_PLATE = "omnix_cal_plate_v5_M5.stl"

    def save_cal_plate(self):
        """Copy the bundled calibration plate (v5) STL to where the user picks."""
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), self.CAL_PLATE)
        if not os.path.isfile(src):
            return dict(ok=False, msg=f"{self.CAL_PLATE} is missing from this install.")
        path = self._dialogs.save(self.CAL_PLATE)
        if not path:
            return dict(ok=False, msg="")
        import shutil

        shutil.copyfile(src, path)
        return dict(ok=True, path=path, msg=f"Saved {os.path.basename(path)}. Print it, bolt it down with BACK toward the column, then burn the square.")

    # ================================================================== Laser
    def _log(self, *parts):
        self._log_lines.append(" ".join(str(p) for p in parts))

    def laser_images(self):
        """Board images the laser can burn: the current Gerber images (not rotated) plus any opened PNGs."""
        items = []
        with self._lock:
            if self._board.files:
                try:
                    for name, img, dpi in self._images(rot=False):
                        items.append(dict(name=name, label=_friendly(name), src="gerber", thumb=self._thumb(img),
                                          mm=img.shape[1] * 25.4 / dpi))
                except ValueError:
                    pass
        for name, im in self._extra_imgs.items():
            burn = np.array(im.convert("L")) < 128
            if "_rot180" in name:          # shown (and burned) turned back to the machine view
                burn = burn[::-1, ::-1]
            d = im.info.get("dpi")
            mm = im.width * 25.4 / round(float(d[0]), 1) if d and d[0] else None
            items.append(dict(name=name, label=name, src="file", thumb=self._thumb(burn), mm=mm))
        names = {i["name"] for i in items}
        for i in items:
            mk = G.mask_name(i["name"])
            i["is_mask"], i["mask"] = _is_mask(i["name"]), mk if mk in names else None
        return items

    def _thumb(self, burn):
        im = Image.fromarray(np.where(burn, 24, 255).astype(np.uint8), "L")
        im = im.resize((700, max(1, round(700 * im.height / im.width))), Image.BOX)
        return _data_url(im)

    def open_png(self):
        """Native dialog for a PNG (see open_gerbers). None when cancelled."""
        paths = self._dialogs.open(("PNG images (*.png)", "All files (*.*)"))
        if not paths:
            return None
        with open(paths[0], "rb") as fh:
            return self.add_png(os.path.basename(paths[0]), base64.b64encode(fh.read()).decode())

    def add_png(self, name, b64):
        im = Image.open(io.BytesIO(base64.b64decode(b64)))
        im.load()
        if im.width != im.height:
            return dict(ok=False, msg=f"{name} is {im.width} × {im.height}; use a square 70 × 70 field image.")
        self._extra_imgs[name] = im
        return dict(ok=True, name=name)

    def laser_scan(self):
        self._log("--- Checking USB")
        if self._running:
            return dict(found=False, rc=3, lines=["A job is running."], kind=None)
        lines = []
        kind = LZ.detect()
        with self._usb:
            rc = LZ.scan(log=lambda *p: (lines.append(" ".join(map(str, p))), self._log(*p)))
        return dict(found=rc == 0, rc=rc, lines=lines, kind=kind or "lmc")

    def laser_status(self, since=0):
        alert, self._alert = self._alert, None
        return dict(lines=self._log_lines[since:], n=len(self._log_lines), prog=self._prog, running=self._running,
                    state=self._state, door=self._door, alert=alert)

    def laser_door(self):
        """Omni X door state: 'open', 'closed' or 'unknown' (laser off/unplugged, or ComMarker has it).
        During a job this is the job's own last reading, so the poll never interrupts it."""
        if self._running or not self._usb.acquire(blocking=False):
            return dict(door=self._door or "unknown", live=False)
        try:
            from . import bsl
            _, is_open = bsl.read_door()
            self._door = "open" if is_open else "closed"
            return dict(door=self._door, live=True)
        except Exception as e:  # noqa: BLE001 - not connected, busy, not Windows...
            self._door = None
            return dict(door="unknown", live=False, msg=str(e)[:200])
        finally:
            self._usb.release()

    def laser_abort(self):
        self._abort_ev.set()
        self._log("Abort requested.")
        return True

    def _args(self, o, live, mask=False):
        """The job's settings. mask=True takes speed, freq, power, pulse and passes from the solder-mask set."""
        o_all = o
        if mask:
            o = {**o, **{k: o.get("mask_" + k) for k in ("speed", "freq", "power", "pulse", "passes")}}
        pre = "Solder mask: " if mask else ""
        a = {}
        for k in ("speed", "freq", "power", "passes", "size", "field", "max_power"):
            a[k] = _num(o.get(k))
            if a[k] is None or a[k] <= 0:
                raise ValueError(f"{pre}{k.replace('_', ' ').capitalize()} must be a positive number.")
        line = _num(o.get("line"))
        source = o.get("source") or LZ.OMNIX
        pulse = None
        if source == LZ.OMNIX:
            pulse = _num(o.get("pulse"), 1.0)
            if pulse is None or pulse <= 0:
                raise ValueError(f"{pre}Pulse width must be a positive number.")
            from . import bsl
            try:                                # checked here so a bad mask setting stops the job before the copper burns
                bsl.check_settings(a["speed"], a["freq"] * 1e3, pulse, int(a["passes"]))
            except ValueError as e:
                raise ValueError(f"{pre}{e}") from None
        lens = o.get("lens") or "A"
        if lens not in ("A", "B"):
            raise ValueError("Field lens must be A or B.")
        fl_mult = _num(o.get("fl_mult"), 1.0)
        if fl_mult is None or not (1 <= fl_mult <= 5):
            raise ValueError("Front-left passes multiplier must be 1 to 5.")
        if o.get("job") != "calsquare":  # the cal square's fixed settings must not overwrite the Laser tab's saved ones
            self._cfg["laser"] = {k: o_all.get(k) for k in ("speed", "freq", "power", "pulse", "passes", "mask_speed", "mask_freq",
                                                        "mask_power", "mask_pulse", "mask_passes", "size", "field", "lens", "max_power", "line", "flip_x", "flip_y", "swap_xy", "cor", "source", "fl_mult")}
            self._save_cfg()
        return types.SimpleNamespace(speed=a["speed"], travel=4000, freq=a["freq"], power=a["power"], max_power=a["max_power"],
                                     pulse=pulse, passes=int(a["passes"]), field=a["field"], cor=(o.get("cor") or None),
                                     source=source, lens=lens, verbose=False, live=live, size=a["size"], line=line,
                                     flip_x=bool(o.get("flip_x")), flip_y=bool(o.get("flip_y")), swap_xy=bool(o.get("swap_xy")),
                                     fl_mult=fl_mult)

    def laser_job(self, o):
        """Describe the job without running it: what will be burned, how long, and the paths for the preview."""
        try:
            stages = self._stages(o, False)
        except ValueError as e:
            return dict(ok=False, msg=str(e))
        out = []
        def size(groups):
            return (sum(len(g) for g in groups),
                    sum(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 for g in groups for x0, y0, x1, y1 in g))
        for a, groups, label, mask in stages:
            n, length = size(groups)
            t = a.passes * (length / a.speed + n * 0.0004)
            n_x = LZ.extra_passes(a) if a.source == LZ.OMNIX else 0
            if n_x:
                xn, xlen = size(LZ.split_front_left(groups, a.field))
                t += n_x * (xlen / a.speed + xn * 0.0004)
            out.append(dict(label=label, mask=mask, segments=n, length=round(length), seconds=round(t),
                            fl_passes=a.passes + n_x))
        return dict(ok=True, label=", then ".join(s["label"] for s in out), stages=out,
                    **{k: sum(s[k] for s in out) for k in ("segments", "length", "seconds")})

    def _stages(self, o, live):
        """What one press of Fire runs, in order: [(args, groups, label, is_mask)]. A copper image is followed by
        its solder-mask image. o['copper_on'] / o['mask_on'] False leaves that layer out; test squares ignore both."""
        image = o.get("image") if o.get("job") == "image" else None
        todo = [(image, False)]
        if image:
            mk = image if _is_mask(image) else G.mask_name(image)
            todo = [(image, False)] if mk != image and o.get("copper_on", True) else []
            if mk and o.get("mask_on", True) and (mk == image or self._has_image(mk)):
                todo.append((mk, True))
            if not todo:
                raise ValueError("Nothing to burn: tick Copper or Solder mask in Laser settings, or choose another image.")
        out = []
        for name, mask in todo:
            a = self._args(o, live, mask)
            groups, label = self._groups({**o, "image": name}, a)
            if groups:
                out.append((a, groups, label, mask))
            elif not out:                           # a mask after copper can have no openings: it is just skipped
                raise ValueError(f"{label}: nothing to burn in this image.")
        return out

    def _has_image(self, name):
        if name in self._extra_imgs:
            return True
        with self._lock:
            return bool(self._board.files) and any(n == name for n, _, _ in self._images(rot=False))

    def _groups(self, o, a):
        if o.get("job") == "calsquare":
            # plain 70 x 70 mm square centred on the field, for calibration plate v4/v5 (no cross or L)
            c, h = a.field / 2, 35.0
            pts = [(c - h, c - h), (c + h, c - h), (c + h, c + h), (c - h, c + h), (c - h, c - h)]
            return [[(p[0], p[1], q[0], q[1]) for p, q in zip(pts, pts[1:])]], "70 mm calibration square"
        if o.get("job") == "square":
            if a.size > a.field:
                raise ValueError("The test square can't be bigger than the lens field.")
            return ([[(p[0][0], p[0][1], p[1][0], p[1][1]) for p in zip(pts, pts[1:])] for pts in LZ.square_paths(a.field, a.size)],
                    f"{a.size:g} mm test square")
        name = o.get("image")
        if not name:
            raise ValueError("Choose a board image.")
        dpi = None
        if name in self._extra_imgs:
            im = self._extra_imgs[name]
            d = im.info.get("dpi")
            dpi = round(float(d[0]), 1) if d and d[0] and abs(d[0] - d[1]) < 0.01 else None  # PNG stores 1200 dpi as 1199.9976
        else:
            dpi = self._settings.dpi
            with self._lock:
                found = [img for n, img, _ in self._images(rot=False) if n == name]
            if not found:
                raise ValueError("That image is no longer available; choose it again.")
            im = Image.fromarray(np.where(found[0], 0, 255).astype(np.uint8), "L")
        pitch = 25.4 / dpi if dpi else None
        if pitch and im.width * pitch > a.field + 1e-6:
            raise ValueError(f"The image is {im.width * pitch:.2f} mm wide, larger than the lens field ({a.field:g} mm).")
        # a file saved for ComMarker ('..._rot180_...') is turned back to the machine view first
        groups, _ = LZ.png_runs(im, a.field, a.line, pitch_mm=pitch, rotated180=name in self._extra_imgs and "_rot180" in name)
        return groups, _friendly(name)

    def laser_run(self, o, live=False, confirm=""):
        """Start a job. A live run needs confirm='FIRE', which the window sends when the confirmation box's Fire button is pressed."""
        if self._running:
            return dict(ok=False, msg="A job is already running.")
        try:
            stages = self._stages(o, live)
        except ValueError as e:
            return dict(ok=False, msg=str(e))
        a = stages[0][0]
        if live:
            for s, _, _, mask in stages:
                if s.source != LZ.OMNIX and s.power > s.max_power:
                    return dict(ok=False, msg=f"{'Solder mask power' if mask else 'Power'} {s.power:g}% is above Max power {s.max_power:g}%.")
            if str(confirm).strip() != "FIRE":
                return dict(ok=False, msg="Not fired: FIRE was not typed.")
            if a.source == LZ.OMNIX and self.laser_door()["door"] == "open":
                self._log("Not fired: the laser door is open.")
                return dict(ok=False, door="open", msg="Not fired: the laser door is open. Close it, then fire again.")
        self._abort_ev.clear()
        self._prog, self._running = 0.0, True
        n = len(stages)
        self._state = "Firing…" if live else "Dry run…"

        def work():
            try:
                rc = 0
                with self._usb:                     # held for the whole queue
                    for i, (a, groups, label, _) in enumerate(stages):
                        if self._abort_ev.is_set():
                            rc = 130
                        if rc:
                            self._log(f"Not started: {label}")
                            break
                        step = f" ({i + 1} of {n})" if n > 1 else ""
                        self._state = f"{'Firing' if live else 'Dry run'}: {label}{step}…"
                        self._log(f"--- {'LIVE' if live else 'Dry run'}{step}: {label}")
                        rc = LZ.run_paths(a, groups, label, confirm=lambda: True, abort=self._abort_ev,
                                          progress=lambda f, p, i=i: setattr(self, "_prog", (i + f) / n), log=self._log)
                if rc == LZ.DOOR_OPEN_RC:
                    self._alert = "door"
                self._state = {0: "Finished." if live else "Dry run finished: nothing was sent to the laser.",
                               130: "Aborted.",
                               LZ.DOOR_OPEN_RC: "Stopped: the laser door was opened, so the job was aborted."
                               }.get(rc, "Stopped: see the log.")
            except Exception as e:  # noqa: BLE001
                self._log("Error:", e)
                self._state = "Error: see the log."
            finally:
                self._running = False

        threading.Thread(target=work, daemon=True).start()
        return dict(ok=True)

    def laser_focus(self):
        """Omni X autofocus (ComMarker's Focus button). Blocks for the few seconds it takes.
        Returns ok, height (mm), msg, and range=True when the height is out of the sensor's range."""
        if self._running:
            return dict(ok=False, msg="A job is running.")
        self._running, self._prog, self._state = True, 0.0, "Focusing…"
        self._log("--- Focus")
        try:
            with self._usb:
                rc, h, msg = LZ.focus_omnix(log=self._log)
        except Exception as e:  # noqa: BLE001
            rc, h, msg = 1, None, f"Focus failed: {e}"
            self._log("Error:", e)
        finally:
            self._running = False
        self._state = "Focused." if rc == 0 else "Focus failed: height out of range." if rc == LZ.FOCUS_RANGE_RC else "Focus failed: see the log."
        return dict(ok=rc == 0, height=h, msg=msg, range=rc == LZ.FOCUS_RANGE_RC)

    def laser_preview(self, o):
        """Omni X guide-light preview (laser off) of the job, until it times out or Abort is pressed."""
        if self._running:
            return dict(ok=False, msg="A job is already running.")
        try:
            a, groups, label, _ = self._stages(o, False)[0]     # the first layer that Fire would burn
        except ValueError as e:
            return dict(ok=False, msg=str(e))
        if a.source != LZ.OMNIX:
            return dict(ok=False, msg="Preview is only available for the Omni X controller.")
        self._abort_ev.clear()
        self._prog, self._running, self._state = 0.0, True, "Previewing (open the door to see it)…"
        self._log(f"--- Preview: {label}")

        def work():
            try:
                with self._usb:
                    rc = LZ.preview_omnix(a, groups, label, abort=self._abort_ev, log=self._log)
                self._state = "Preview finished." if rc == 0 else "Preview failed: see the log."
            except Exception as e:  # noqa: BLE001
                self._log("Error:", e)
                self._state = "Error: see the log."
            finally:
                self._running = False

        threading.Thread(target=work, daemon=True).start()
        return dict(ok=True)
