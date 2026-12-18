"""TraceBadger install check: run by "Diagnose.bat". Prints everything to stdout (the .bat saves it to a log).

Checks each library import one by one, the local web server the window loads its page from,
and (last) opens the app from source with pywebview debug logging for up to 60 s.
"""
import importlib
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODS = ["numpy", "scipy", "scipy.ndimage", "PIL", "skia", "manifold3d", "webview", "bottle", "clr_loader",
        "pythonnet", "clr", "galvo", "usb", "usb.backend.libusb1", "libusb_package", "PyInstaller"]


def section(t):
    print(f"\n===== {t} =====", flush=True)


section("Python")
print(sys.version)
print(sys.executable)
print("64-bit:", sys.maxsize > 2**32, " platform:", __import__("sysconfig").get_platform(), "(the wheels need win-amd64)")

section("Library imports")
for m in MODS:
    try:
        mod = importlib.import_module(m)
        print(f"OK    {m:22s} {getattr(mod, '__version__', '')}")
    except Exception as e:
        print(f"FAIL  {m:22s} {type(e).__name__}: {e}")

section("pip check")
print(subprocess.run([sys.executable, "-m", "pip", "check"], capture_output=True, text=True).stdout)

section("pythonnet / .NET (the window needs it)")
try:
    import clr  # noqa: F401
    import System
    print("OK  .NET", System.Environment.Version)
except Exception:
    traceback.print_exc(file=sys.stdout)

section("libusb backend")
try:
    import libusb_package
    import usb.backend.libusb1 as l1
    print("backend:", l1.get_backend(find_library=libusb_package.find_library))
except Exception:
    traceback.print_exc(file=sys.stdout)

section("Local web server (127.0.0.1) - older builds loaded the window's page this way")
for host in ("localhost", "127.0.0.1"):
    try:
        print(host, "->", socket.getaddrinfo(host, 80, socket.AF_INET)[0][4])
    except Exception as e:
        print(host, "-> FAIL", e)
try:
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    print(f"serve + fetch on 127.0.0.1:{port}:", opener.open(f"http://127.0.0.1:{port}/", timeout=5).read())
    srv.shutdown()
except Exception:
    traceback.print_exc(file=sys.stdout)

section("Opening the app from source with pywebview debug logging (close the window, or it stops after 60 s)")
env = dict(os.environ, PYWEBVIEW_LOG="debug", PYTHONUNBUFFERED="1")
code = ("import logging,sys; logging.basicConfig(level=logging.DEBUG, stream=sys.stdout);"
        "import webview; from ece453lab import app; "
        "_s=webview.start; webview.start=lambda *a,**k: _s(*a, **dict(k, debug=True)); app.main()")
try:
    p = subprocess.Popen([sys.executable, "-c", code], cwd=HERE, env=env, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, errors="replace")
    t0 = time.time()
    out = []
    reader = threading.Thread(target=lambda: out.extend(p.stdout), daemon=True)
    reader.start()
    while p.poll() is None and time.time() - t0 < 60:
        time.sleep(0.5)
    if p.poll() is None:
        p.kill()
        print("(stopped after 60 s)")
    reader.join(2)
    print("".join(out[-300:]))
    print("exit code:", p.returncode)
except Exception:
    traceback.print_exc(file=sys.stdout)
