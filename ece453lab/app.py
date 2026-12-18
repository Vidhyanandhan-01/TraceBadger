"""
TraceBadger (ECE 453 Lab Tools v4) - desktop window.

The interface is ui/index.html (the web page's design) shown in a native window by pywebview
(Microsoft Edge WebView2 on Windows). All processing is Python: see api.py.
Run:  py -m ece453lab          (Windows)      python3 -m ece453lab   (macOS / Linux)
"""
import os
import pathlib

import webview

from .api import Api, Dialogs


def _kind(name, old):
    fd = getattr(webview, "FileDialog", None)
    return getattr(fd, name) if fd else getattr(webview, old)


class WindowDialogs(Dialogs):
    win = None

    def folder(self):
        r = self.win.create_file_dialog(_kind("FOLDER", "FOLDER_DIALOG"))
        return (r[0] if isinstance(r, (list, tuple)) else r) if r else None

    def save(self, name):
        r = self.win.create_file_dialog(_kind("SAVE", "SAVE_DIALOG"), save_filename=name, file_types=("STL files (*.stl)", "All files (*.*)"))
        return (r[0] if isinstance(r, (list, tuple)) else r) if r else None

    def open(self, types, multiple=False):
        r = self.win.create_file_dialog(_kind("OPEN", "OPEN_DIALOG"), allow_multiple=multiple, file_types=tuple(types))
        return ([r] if isinstance(r, str) else list(r)) if r else []


def main():
    d = WindowDialogs()
    api = Api(d)
    ui = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
    html = os.path.join(ui, "index.html")
    icon = os.path.join(ui, "icon.ico")
    # Load the page straight from disk (file://). A plain path makes pywebview serve it from a local
    # web server on 127.0.0.1, which a firewall, antivirus or proxy can block ("can't connect" in the window).
    # The Python API uses WebView2 messages, not that server, and the page's fonts are relative files.
    d.win = webview.create_window("TraceBadger", pathlib.Path(html).as_uri(), js_api=api, width=1440, height=940,
                                  min_size=(1000, 680), background_color="#f7f6f4", text_select=True, maximized=True)
    webview.start(icon=icon if os.path.isfile(icon) else None)


if __name__ == "__main__":
    main()
