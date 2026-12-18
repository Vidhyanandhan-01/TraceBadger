#!/usr/bin/env python3
"""
ECE 453 - Omni X direct USB tool (v2, experimental)

Talks straight to the laser's USB galvo controller with the open-source
`galvoplotter` library (BJJCZ / EZCAD2-style "LMC" boards, USB id 9588:9899),
instead of going through ComMarker Studio.

Everything runs as a DRY RUN by default: commands go to a mock connection and
nothing reaches the laser. Add --live (and type FIRE when asked) to send for real.

  python omnix_direct.py scan
  python omnix_direct.py square                    # dry run: 70x70 test square + orientation mark
  python omnix_direct.py square --live --speed 2000 --freq 60
  python omnix_direct.py png board_passA.png       # dry run: raster-mark an image from the web page
  python omnix_direct.py png board_passA.png --live --passes 10
  python omnix_direct.py serve                     # page + "Send to laser" button (dry runs only)
  python omnix_direct.py serve --allow-live        # page may queue live jobs; each still needs FIRE typed here

Field coordinates are millimetres in the 70 x 70 lens field, origin at the
FRONT-LEFT corner, +X right, +Y back (the same frame as the laser software).
Install:  pip install galvoplotter pyusb pillow libusb-package
"""
import argparse
import builtins
import sys
import time

FIELD_DEFAULT = 70.0


def _use_bundled_libusb():
    """On Windows pyusb needs libusb-1.0.dll; the libusb-package wheel ships it. Use it when available."""
    try:
        import libusb_package
        import usb.backend.libusb1 as l1
    except ImportError:
        return
    if getattr(l1, "_ece453_patched", False):
        return
    orig = l1.get_backend

    def get_backend(find_library=None):
        return orig(find_library=find_library or libusb_package.find_library)

    l1.get_backend = get_backend
    l1._ece453_patched = True


_use_bundled_libusb()
LMC_VID, LMC_PID = 0x9588, 0x9899


# ----------------------------------------------------------------- geometry
class Mapper:
    """Field mm -> 16-bit galvo units, with axis flips/swap for this machine."""

    def __init__(self, field=FIELD_DEFAULT, flip_x=False, flip_y=False, swap_xy=False, galvos_per_mm=None):
        self.field = field
        self.gpm = galvos_per_mm or 65535.0 / field
        self.flip_x, self.flip_y, self.swap = flip_x, flip_y, swap_xy

    def __call__(self, x_mm, y_mm):
        dx, dy = x_mm - self.field / 2, y_mm - self.field / 2
        if self.flip_x:
            dx = -dx
        if self.flip_y:
            dy = -dy
        if self.swap:
            dx, dy = dy, dx
        gx = int(round(32767.5 + dx * self.gpm))
        gy = int(round(32767.5 + dy * self.gpm))
        if not (0 <= gx <= 0xFFFF and 0 <= gy <= 0xFFFF):
            raise ValueError(f"point ({x_mm:.3f}, {y_mm:.3f}) mm is outside the lens field")
        return gx, gy


def square_paths(field, size):
    """Square of `size` mm centred on the field, a centre cross, and an 'L' inside its front-left corner:
    long leg along +X (right), short leg along +Y (back), so a burned test shows the axis directions."""
    c = field / 2
    a, b = c - size / 2, c + size / 2
    paths = [[(a, a), (b, a), (b, b), (a, b), (a, a)]]
    paths += [[(c - 3, c), (c + 3, c)], [(c, c - 3), (c, c + 3)]]
    k = min(3.0, size / 10)
    L = min(9.0, size / 3)
    paths += [[(a + k, a + k + L * 0.66), (a + k, a + k), (a + k + L, a + k)]]
    return paths


def png_runs(path, field, line_mm=None, threshold=128, rotated180=False, pitch_mm=None):
    """Black pixels -> horizontal burn segments (mm), bidirectional. Image top = back of the field (Y = field).
    `path` may be a file path or a PIL image; rotated180=True undoes the web page's 'Rotate output 180°'."""
    from PIL import Image

    im = (path if hasattr(path, "convert") else Image.open(path)).convert("L")
    if rotated180:
        im = im.rotate(180)
    w, h = im.size
    # Pixel size: from the image's DPI when given (pitch_mm), so a 70 x 70 mm image is always 70 x 70 mm
    # and "field" only sets the laser's scale; otherwise the image is taken to be exactly field x field mm.
    px = pitch_mm or field / w
    if not pitch_mm and abs(field / h - px) > 1e-6:
        raise ValueError(f"{path}: image is {w}x{h}; expected a square field image from the web page")
    ox, top = (field - w * px) / 2, (field + h * px) / 2   # image centred on the field centre
    step = 1 if not line_mm else max(1, round(line_mm / px))
    import numpy as np

    dark = np.asarray(im, dtype=np.uint8)[::step] < threshold
    pad = np.zeros((dark.shape[0], 1), bool)
    edges = np.diff(np.hstack([pad, dark, pad]).astype(np.int8), axis=1)
    rows, forward = [], True
    for i in range(dark.shape[0]):
        e = edges[i]
        starts = np.flatnonzero(e == 1)
        if not len(starts):
            continue
        ends = np.flatnonzero(e == -1)
        y = top - (i * step + 0.5) * px
        segs = [(ox + a * px, ox + b * px) for a, b in zip(starts.tolist(), ends.tolist())]
        if not forward:
            segs = [(b, a) for a, b in reversed(segs)]
        rows.append([(a, y, b, y) for a, b in segs])
        forward = not forward
    return rows, px * step


# ----------------------------------------------------------------- ComMarker Omni X (BSL board, bsl.py)
OMNIX = "omnix"
DOOR_OPEN_RC = 3             # run_omnix() result when the door was open / opened (nothing fired, or job aborted)
# "Lens field" equal to the lens's own field (70 for lens A) uses ComMarker's exact scale;
# 70.22 shrinks everything by 70/70.22, and so on.


def detect():
    """'omnix' if the Omni X is on the Cypress driver, else None (the LMC check is in scan())."""
    try:
        from . import bsl
        return OMNIX if bsl.find_device_paths() else None
    except Exception:  # noqa: BLE001 (not Windows, no driver)
        return None


def scan_omnix(log=print):
    """Read-only check of the Omni X: connect, handshake, one status read. Returns True if it answered."""
    from . import bsl
    try:
        lz = bsl.OmniX(log=log)
    except bsl.LaserNotFound as e:
        log(str(e))
        return False
    try:
        lz.sync()
        info = lz.device_info()
        st = lz.status()
        serial = info["fffb_0111"][10:22].hex()
        log(f"ComMarker Omni X (BSL board, 04B4:1004) found, serial {serial}.")
        log(f"State: {'idle' if st[10] == 1 else 'busy (%02x)' % st[10]}, door {'OPEN' if lz.door_open(st) else 'closed'}.")
        return True
    except Exception as e:  # noqa: BLE001
        log("The Omni X is connected but did not answer:", e)
        return False
    finally:
        lz.close()


def _omnix_mapper(args):
    """Field mm (origin front-left, +X right, +Y back) -> bsl mm (origin field centre), with flips/swap/scale.
    No extra rotation: the orientation was checked on the Omni X 2026-11-28 and is correct as is."""
    from . import bsl
    bsl.set_lens(getattr(args, "lens", None) or "A")
    F = args.field
    k = bsl.LENSES[bsl.LENS]["field"] / F

    def m(x, y):
        dx, dy = x - F / 2, y - F / 2
        if not (-F / 2 - 1e-6 <= dx <= F / 2 + 1e-6 and -F / 2 - 1e-6 <= dy <= F / 2 + 1e-6):
            raise ValueError(f"point ({x:.3f}, {y:.3f}) mm is outside the lens field")
        if args.flip_x:
            dx = -dx
        if args.flip_y:
            dy = -dy
        if args.swap_xy:
            dx, dy = dy, dx
        return dx * k, dy * k
    return m


def _omnix_polys(args, segments_by_group):
    from . import bsl
    m = _omnix_mapper(args)
    polys = [[m(x, y) for x, y in p] for p in bsl.polylines_from_segments(segments_by_group)]
    for p in polys:
        for x, y in p:
            bsl._xy(x, y)          # raises if outside the galvo range
    return polys


def split_front_left(segments_by_group, field):
    """The part of the job on the FRONT-LEFT side of the field diagonal that runs from the back-left
    corner to the front-right corner (x + y < field, field frame: origin front-left, +X right, +Y back).
    Segments crossing the diagonal are cut at it."""
    out = []
    for g in segments_by_group:
        ng = []
        for x0, y0, x1, y1 in g:
            s0, s1 = x0 + y0 - field, x1 + y1 - field
            if s0 > 0 and s1 > 0:
                continue
            if s0 > 0 or s1 > 0:                    # crosses: keep the front-left piece
                t = s0 / (s0 - s1)
                xm, ym = x0 + (x1 - x0) * t, y0 + (y1 - y0) * t
                x0, y0, x1, y1 = (x0, y0, xm, ym) if s0 <= 0 else (xm, ym, x1, y1)
            if abs(x1 - x0) + abs(y1 - y0) > 1e-6:
                ng.append((x0, y0, x1, y1))
        if ng:
            out.append(ng)
    return out


def extra_passes(args):
    """Passes added to the front-left half: its total is round(passes x front-left multiplier)."""
    k = float(getattr(args, "fl_mult", 1.0) or 1.0)
    return max(0, round(args.passes * k) - args.passes)


def _omnix_pulse(args):
    return float(args.pulse) if args.pulse else 1.0


def run_omnix(args, segments_by_group, label, confirm=None, abort=None, progress=None, log=print):
    from . import bsl
    try:
        polys = _omnix_polys(args, segments_by_group)
        pulse = _omnix_pulse(args)
        bsl.check_settings(args.speed, args.freq * 1e3, pulse, args.passes)
        n_x = extra_passes(args)
        xpolys = _omnix_polys(args, split_front_left(segments_by_group, args.field)) if n_x else []
        if not xpolys:
            n_x = 0
    except ValueError as e:
        log("Refusing:", e)
        return 1
    body, t_pass = bsl.mark_records(polys, args.speed)
    xbody, t_x = bsl.mark_records(xpolys, args.speed) if n_x else ([], 0.0)
    n_mark = sum(1 for r in body if r[1] == 0x45)
    n_xmark = sum(1 for r in xbody if r[1] == 0x45)
    burn = sum(((p[i + 1][0] - p[i][0]) ** 2 + (p[i + 1][1] - p[i][1]) ** 2) ** 0.5
               for p in polys for i in range(len(p) - 1))
    log(f"{label}: {len(polys)} lines, {burn:.0f} mm of burn per pass, {args.passes} pass(es), "
        f"about {(args.passes * t_pass + n_x * t_x) / 60:.1f} min")
    if n_x:
        log(f"front-left half (below the back-left to front-right diagonal): {args.passes + n_x} passes "
            f"({args.passes} full + {n_x} extra, spread between them)")
    log(f"settings (Omni X, lens {bsl.LENS}): speed {args.speed:g} mm/s, frequency {args.freq:g} kHz, "
        f"pulse width {pulse:g} us, axes flip_x={args.flip_x} flip_y={args.flip_y} swap={args.swap_xy}, "
        f"field {args.field:g} mm")
    if args.cor:
        log("Note: the .cor correction file is not used for the Omni X yet.")
    if not args.live:
        pk = (sum(len(r) for r in body) * args.passes + sum(len(r) for r in xbody) * n_x) / 486
        log(f"DRY RUN: nothing is sent to the laser. The job is {len(body) * args.passes + len(xbody) * n_x} records "
            f"({n_mark * args.passes + n_xmark * n_x} laser-on), about {pk:.0f} USB packets.")
        return 0
    if not (confirm or _terminal_confirm)():
        log("Cancelled.")
        return 1
    try:
        lz = bsl.OmniX(log=log, allow_motion=True)
    except bsl.LaserNotFound as e:
        log(str(e))
        return 1
    try:
        lz.sync()
        lz.device_info()
        lz.session_setup()
        lz.mark(polys, speed=args.speed, freq_hz=args.freq * 1e3, pulse_us=pulse, fire=True,
                passes=args.passes, abort=abort, progress=(lambda f: progress(f, 1)) if progress else None,
                extra_polylines=xpolys, extra_passes=n_x)
    except KeyboardInterrupt:
        log("Aborted.")
        return 130
    except bsl.DoorOpen as e:
        log("Stopped:", e)
        return DOOR_OPEN_RC
    except PermissionError as e:
        log("Stopped:", e)
        return 1
    except Exception as e:  # noqa: BLE001
        log("Laser error:", e)
        return 1
    finally:
        lz.close()
    log("done.")
    return 0


def preview_omnix(args, segments_by_group, label, abort=None, log=print, seconds=20.0):
    """Guide-light preview, laser OFF: the paths themselves when small, else the job's outline box."""
    from . import bsl
    try:
        polys = _omnix_polys(args, segments_by_group)
    except ValueError as e:
        log("Refusing:", e)
        return 1
    if not polys:
        log("Nothing to preview.")
        return 1
    if sum(len(p) for p in polys) > 400:
        xs = [x for p in polys for x, _ in p]
        ys = [y for p in polys for _, y in p]
        x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
        polys = [[(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]]
        log(f"Preview: outline of {label}, {x1 - x0:.1f} x {y1 - y0:.1f} mm, for up to {seconds:g} s (Abort stops it).")
    else:
        log(f"Preview: {label}, for up to {seconds:g} s (Abort stops it).")
    try:
        lz = bsl.OmniX(log=log, allow_motion=True)
    except bsl.LaserNotFound as e:
        log(str(e))
        return 1
    try:
        lz.sync()
        lz.device_info()
        lz.session_setup()
        lz.preview(polys, seconds=seconds, abort=abort)
    except Exception as e:  # noqa: BLE001
        log("Preview error:", e)
        return 1
    finally:
        lz.close()
    log("Preview finished.")
    return 0


FOCUS_RANGE_RC = 4           # focus_omnix() result when the height is out of the sensor's range (nothing moved)


def focus_omnix(log=print):
    """ComMarker's Focus button: measure the height and move the head to the focus distance.
    Returns (rc, height_mm or None, message)."""
    from . import bsl
    try:
        lz = bsl.OmniX(log=log, allow_motion=True)
    except bsl.LaserNotFound as e:
        log(str(e))
        return 1, None, str(e)
    try:
        lz.sync()
        lz.device_info()
        lz.session_setup()
        h = lz.focus()
    except bsl.HeightOutOfRange as e:
        log("Focus:", e)
        return FOCUS_RANGE_RC, None, str(e)
    except Exception as e:  # noqa: BLE001
        log("Focus error:", e)
        return 1, None, f"Focus failed: {e}"
    finally:
        lz.close()
    log(f"Focused: {h:.3f} mm (target {bsl.FOCUS_TARGET_MM:.3f} mm).")
    return 0, h, f"Focused at {h:.2f} mm."


# ----------------------------------------------------------------- device
def scan(log=print):
    if detect() == OMNIX:
        return 0 if scan_omnix(log) else 1
    try:
        import usb.core
    except ImportError:
        log("pyusb is not installed: pip install pyusb")
        return 1
    try:
        devs = list(usb.core.find(find_all=True))
    except Exception as e:  # no libusb backend
        log("Could not list USB devices:", e)
        log("On Windows: pip install libusb-package, and give the laser the WinUSB driver with Zadig (see README).")
        return 1
    found = False
    for d in devs:
        tag = ""
        if (d.idVendor, d.idProduct) == (LMC_VID, LMC_PID):
            tag = "  <-- BJJCZ LMC galvo controller (supported)"
            found = True
        log(f"{d.idVendor:04x}:{d.idProduct:04x}  bus {d.bus} addr {d.address}{tag}")
    log()
    log("LMC controller found." if found else "No 9588:9899 controller found. Is the laser on and plugged in? "
          "If Device Manager shows it but this list does not, the driver needs switching (see README).")
    return 0 if found else 2


def make_controller(args, live):
    from galvo import GalvoController

    c = GalvoController(
        mock=not live,
        cor_file=args.cor,
        galvos_per_mm=65535.0 / args.field,
        mark_speed=args.speed,
        travel_speed=args.travel,
        power=args.power,
        frequency=args.freq,
        pulse_width=int(args.pulse) if args.pulse else None,
        usb_log=(print if args.verbose else (lambda *_: None)),
    )
    c.source = args.source
    return c


def _terminal_confirm():
    try:
        ans = input("LIVE: the laser will fire. Door closed, plate bolted, height unchanged? Type FIRE to continue: ")
    except EOFError:  # no keyboard attached to this process: never fire
        return False
    return ans.strip() == "FIRE"


def run_paths(args, segments_by_group, label, confirm=None, abort=None, progress=None, log=print):
    if getattr(args, "source", None) == OMNIX:
        return run_omnix(args, segments_by_group, label, confirm, abort, progress, log)
    m = Mapper(args.field, args.flip_x, args.flip_y, args.swap_xy)
    # validate every point before anything is sent
    n_mark, mark_len = 0, 0.0
    try:
        for group in segments_by_group:
            for (x0, y0, x1, y1) in group:
                m(x0, y0), m(x1, y1)
                n_mark += 1
                mark_len += ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
    except ValueError as e:
        log("Refusing:", e)
        return 1
    est = args.passes * (mark_len / args.speed + n_mark * 0.0004)
    log(f"{label}: {n_mark} burn segments, {mark_len:.0f} mm of burn per pass, {args.passes} pass(es), "
          f"about {est/60:.1f} min at {args.speed:g} mm/s")
    log(f"settings: speed {args.speed:g} mm/s, frequency {args.freq:g} kHz, power {args.power:g}%, "
          f"pulse {args.pulse}, source '{args.source}', axes flip_x={args.flip_x} flip_y={args.flip_y} swap={args.swap_xy}")
    live = args.live
    if live:
        if args.power > args.max_power:
            log(f"Refusing: power {args.power}% is above --max-power {args.max_power}%.")
            return 1
        if not (confirm or _terminal_confirm)():
            log("Cancelled.")
            return 1
    else:
        log("DRY RUN (mock connection): nothing is sent to the laser. Add --live to fire.")
    try:
        c = make_controller(args, live)
    except ImportError:
        log("galvoplotter is not installed: pip install galvoplotter pyusb pillow libusb-package")
        return 1
    sent = {"n": 0}
    if not live and not args.verbose:
        # count the packets instead of printing them
        orig = c.send
        def counting_send(data, read=True):
            sent["n"] += 1
            return orig(data, read)
        c.send = counting_send
        _print = builtins.print
        builtins.print = lambda *a, **k: None
    try:
        total = max(1, args.passes * len(segments_by_group))
        done = 0
        for p in range(args.passes):
            with c.marking() as mk:
                mk.set(mark_speed=args.speed, travel_speed=args.travel, power=args.power,
                       frequency=args.freq, pulse_width=args.pulse)
                for group in segments_by_group:
                    if abort is not None and abort.is_set():
                        raise KeyboardInterrupt
                    for (x0, y0, x1, y1) in group:
                        mk.goto(*m(x0, y0))
                        mk.mark(*m(x1, y1))
                    done += 1
                    if progress and done % 50 == 0:
                        progress(done / total, p + 1)
            c.wait_for_machine_idle()
            if progress:
                progress(done / total, p + 1)
    except (ConnectionError, ConnectionRefusedError, OSError) as e:
        if not live and not args.verbose:
            builtins.print = _print
        log("Could not talk to the controller:", e)
        log("Run `python omnix_direct.py scan` and check the driver notes in README.")
        return 1
    except KeyboardInterrupt:
        if not live and not args.verbose:
            builtins.print = _print
        log("\nAborting...")
        c.abort()
        return 130
    finally:
        if not live and not args.verbose:
            builtins.print = _print
        c.shutdown()
    if not live:
        log(f"dry run finished: {sent['n']} controller packets would have been sent.")
    else:
        log("done.")
    return 0


# ----------------------------------------------------------------- local server for the web page
def serve(args):
    """Serve the lab-tools page on this computer and take jobs from its 'Send to laser' button.
    The page can only queue jobs; a live job still needs FIRE typed in this terminal."""
    import base64, io, json, os, queue, secrets, threading, types, webbrowser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from PIL import Image

    here = os.path.dirname(os.path.abspath(__file__))
    page = args.page or os.path.join(here, "ECE453_lab_tools_v2_offline.html")
    if not os.path.exists(page):
        print(f"Page not found: {page}\nPut ECE453_lab_tools_v2_offline.html next to this script, or pass --page.")
        return 1
    token = secrets.token_urlsafe(18)
    html = open(page, encoding="utf-8").read().replace(
        "<head>", "<head><script>window.OMNIX_LOCAL=" + json.dumps({"token": token, "allowLive": args.allow_live,
                                                                        "maxPower": args.max_power}) + "</script>", 1)
    origin_ok = {f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}"}
    jobs_dir = os.path.join(here, "jobs")
    os.makedirs(jobs_dir, exist_ok=True)
    state = {"state": "idle", "msg": "Ready. Send a job from the page.", "progress": 0, "pass": 0, "job": None}
    lock, q, abort = threading.Lock(), queue.Queue(), threading.Event()

    def set_state(**kw):
        with lock:
            state.update(kw)

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self):
            o = self.headers.get("Origin")
            return self.headers.get("X-Omnix-Token") == token and (o is None or o in origin_ok)

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                return self._send(200, html, "text/html; charset=utf-8")
            if self.path == "/api/status":
                if not self._authorised():
                    return self._send(403, '{"error":"forbidden"}')
                with lock:
                    return self._send(200, json.dumps(state))
            self._send(404, '{"error":"not found"}')

        def do_POST(self):
            if not self._authorised():
                return self._send(403, '{"error":"forbidden"}')
            n = int(self.headers.get("Content-Length") or 0)
            if n > 40_000_000:
                return self._send(413, '{"error":"too large"}')
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, '{"error":"bad json"}')
            if self.path == "/api/abort":
                abort.set()
                set_state(msg="Abort requested.")
                return self._send(200, '{"ok":true}')
            if self.path != "/api/job":
                return self._send(404, '{"error":"not found"}')
            with lock:
                if state["state"] in ("queued", "waiting", "running"):
                    return self._send(409, json.dumps({"error": "busy: " + state["msg"]}))
            try:
                job = _parse_job(body, args)
            except ValueError as e:
                return self._send(400, json.dumps({"error": str(e)}))
            if job["kind"] == "png":
                raw = base64.b64decode(body["png"].split(",")[-1])
                fn = os.path.join(jobs_dir, os.path.basename(job["name"]) or "job.png")
                open(fn, "wb").write(raw)
                job["image"] = Image.open(io.BytesIO(raw))
            abort.clear()
            set_state(state="queued", msg="Queued: " + job["name"], progress=0, **{"pass": 0}, job=job["name"])
            q.put(job)
            self._send(200, '{"ok":true}')

    srv = ThreadingHTTPServer(("127.0.0.1", args.port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Serving the lab tools at {url}  (only this computer can reach it)")
    print("Live jobs are " + ("ALLOWED, each still needs FIRE typed here." if args.allow_live else
                              "OFF: start with --allow-live to let the page send live jobs."))
    print("Ctrl+C here stops the server.\n")
    if not args.no_browser:
        webbrowser.open(url + "#direct")
    try:
        while True:
            job = q.get()
            a = types.SimpleNamespace(**vars(args))
            for k in ("speed", "freq", "power", "passes", "size", "flip_x", "flip_y", "swap_xy", "live", "line"):
                if k in job:
                    setattr(a, k, job[k])
            if job["kind"] == "square":
                groups = [[(p[0][0], p[0][1], p[1][0], p[1][1]) for p in zip(pts, pts[1:])]
                          for pts in square_paths(a.field, a.size)]
            else:
                groups, pitch = png_runs(job["image"], a.field, a.line, rotated180=job.get("rot180", False))
            print(f"\n--- job from the page: {job['name']} ({'LIVE' if a.live else 'dry run'}) ---")

            def confirm():
                set_state(state="waiting", msg="Waiting: type FIRE in the terminal window to start.")
                ok = _terminal_confirm()
                if ok:
                    set_state(state="running", msg="Running " + job["name"])
                return ok

            def prog(f, p):
                set_state(progress=round(f, 3), **{"pass": p})

            if not a.live:
                set_state(state="running", msg="Dry run: " + job["name"])
            rc = run_paths(a, groups, job["name"], confirm=confirm, abort=abort, progress=prog)
            final = {0: ("done", ("Finished " if a.live else "Dry run finished: ") + job["name"]),
                     130: ("aborted", "Aborted: " + job["name"])}.get(rc, ("error", "Cancelled or failed: " + job["name"]
                                                                        + " (see the terminal)"))
            set_state(state=final[0], msg=final[1], progress=1 if rc == 0 else state["progress"])
    except KeyboardInterrupt:
        print("\nStopping the server.")
        srv.shutdown()
        return 0


def _parse_job(body, args):
    kind = body.get("kind")
    if kind not in ("square", "png"):
        raise ValueError("kind must be 'square' or 'png'")
    j = {"kind": kind, "name": str(body.get("name") or kind)[:120]}
    num = {"speed": (1, 20000), "freq": (1, 4000), "power": (0, 100), "passes": (1, 500), "size": (1, args.field),
           "line": (0.001, 1)}
    for k, (lo, hi) in num.items():
        if body.get(k) is not None:
            v = float(body[k])
            if not lo <= v <= hi:
                raise ValueError(f"{k} {v:g} is outside {lo:g}..{hi:g}")
            j[k] = int(v) if k == "passes" else v
    for k in ("flip_x", "flip_y", "swap_xy", "rot180"):
        j[k] = bool(body.get(k))
    j["live"] = bool(body.get("live"))
    if j["live"] and not args.allow_live:
        raise ValueError("live jobs are off; restart the tool with: serve --allow-live")
    if j.get("power", args.power) > args.max_power:
        raise ValueError(f"power above the tool's --max-power {args.max_power:g}%")
    if kind == "png" and not body.get("png"):
        raise ValueError("no image data")
    return j


def main(argv=None):
    ap = argparse.ArgumentParser(description="ECE 453 Omni X direct USB tool (experimental)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("scan", help="list USB devices and look for the LMC galvo controller")

    def common(sp):
        sp.add_argument("--live", action="store_true", help="really fire the laser (default: dry run)")
        sp.add_argument("--speed", type=float, default=2000, help="mark speed mm/s (default 2000)")
        sp.add_argument("--travel", type=float, default=4000, help="jump speed mm/s (default 4000)")
        sp.add_argument("--freq", type=float, default=60, help="frequency kHz (default 60)")
        sp.add_argument("--power", type=float, default=30, help="power %% (default 30)")
        sp.add_argument("--max-power", type=float, default=50, help="refuse live runs above this power %% (default 50)")
        sp.add_argument("--pulse", type=float, default=None,
                        help="pulse width (Omni X: microseconds, default 1; LMC: controller setting)")
        sp.add_argument("--passes", type=int, default=1)
        sp.add_argument("--field", type=float, default=FIELD_DEFAULT, help="lens field mm (default 70)")
        sp.add_argument("--lens", choices=["A", "B"], default="A",
                        help="Omni X field lens: A = 70x70 (default), B = 150x150 (approximate scale)")
        sp.add_argument("--cor", default=None, help="lens correction file (.cor) from the laser's software")
        sp.add_argument("--source", choices=[OMNIX, "fiber", "co2"], default=OMNIX,
                        help="controller: omnix = ComMarker Omni X direct (default); fiber/co2 = BJJCZ LMC via galvoplotter")
        sp.add_argument("--flip-x", action="store_true")
        sp.add_argument("--flip-y", action="store_true")
        sp.add_argument("--swap-xy", action="store_true")
        sp.add_argument("-v", "--verbose", action="store_true", help="print every packet / USB log line")

    sq = sub.add_parser("square", help="test square centred on the field, centre cross and orientation mark")
    sq.add_argument("--size", type=float, default=20, help="square size mm (default 20; use 70 only after the scale is confirmed)")
    common(sq)
    pg = sub.add_parser("png", help="raster-mark a 70x70 field image from the web page (black = burn)")
    pg.add_argument("image")
    pg.add_argument("--line", type=float, default=None, help="line interval mm (default: one image row)")
    common(pg)
    sv = sub.add_parser("serve", help="serve the lab-tools page here and take jobs from its Send to laser button")
    sv.add_argument("--port", type=int, default=8453)
    sv.add_argument("--page", default=None, help="path to ECE453_lab_tools_v2_offline.html (default: next to this script)")
    sv.add_argument("--allow-live", action="store_true", help="let the page queue live jobs (each still needs FIRE typed here)")
    sv.add_argument("--no-browser", action="store_true")
    sv.add_argument("--size", type=float, default=20)
    sv.add_argument("--line", type=float, default=None)
    common(sv)
    args = ap.parse_args(argv)

    if args.cmd == "scan":
        return scan()
    if args.cmd == "serve":
        return serve(args)
    if args.cmd == "square":
        groups = [[(a[0], a[1], b[0], b[1]) for a, b in zip(pts, pts[1:])] for pts in square_paths(args.field, args.size)]
        return run_paths(args, groups, f"{args.size:g} mm test square")
    if args.cmd == "png":
        rows, pitch = png_runs(args.image, args.field, args.line)
        print(f"image: line interval {pitch:.4f} mm")
        return run_paths(args, rows, args.image)


if __name__ == "__main__":
    sys.exit(main())
