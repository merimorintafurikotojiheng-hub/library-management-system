"""The Windows program: runs the library and shows it in its own window."""
import ctypes
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path

from waitress.server import create_server

import jobs
import library as lib
from app import create_app

NAME = "Library Management System"
WEBVIEW2 = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


def data_dir():
    """Each Windows user gets their own library, kept when the program is updated."""
    base = os.environ.get("LOCALAPPDATA") or Path.home()
    return Path(base) / NAME / "data"


def has_webview2():
    """The window needs Microsoft's WebView2, which Windows 11 and most Windows 10 PCs have."""
    if sys.platform != "win32":
        return False
    import winreg
    for root, prefix in ((winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"),
                         (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
                         (winreg.HKEY_CURRENT_USER, "Software")):
        try:
            with winreg.OpenKey(root, rf"{prefix}\{WEBVIEW2}") as key:
                if winreg.QueryValueEx(key, "pv")[0] not in ("", "0.0.0.0"):
                    return True
        except OSError:
            pass
    return False


def message(text, icon=0x40):
    if sys.platform == "win32":
        ctypes.windll.user32.MessageBoxW(None, text, NAME, icon)
    else:
        input(text)


def network_address():
    """This computer's address on the local network. Nothing is sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.168.0.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return socket.gethostname()


def is_free(port):
    """Windows can let two programs share a port, so check that nobody answers there."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def open_server(app):
    """Listen on this computer only, unless an administrator chose to share the library."""
    db = lib.connect(app.config["DATABASE"])
    shared = lib.get_settings(db)["share_network"]
    db.close()
    port = int(os.environ.get("LIBRARY_PORT", "8000"))
    if is_free(port):
        try:
            server = create_server(app, host="0.0.0.0" if shared else "127.0.0.1", port=port,
                                   threads=8)
            if shared:
                app.config["NETWORK_URL"] = f"http://{network_address()}:{port}"
            return server
        except OSError:
            pass
    # Another program has the port, so take any free one, for this computer only.
    return create_server(app, host="127.0.0.1", port=0, threads=8)


def main():
    app = create_app(data_dir())
    app.config["DESKTOP"] = True
    server = open_server(app)
    jobs.start(app)
    threading.Thread(target=server.run, daemon=True).start()
    url = f"http://127.0.0.1:{server.effective_port}"
    if has_webview2():
        import webview
        webview.settings["ALLOW_DOWNLOADS"] = True
        webview.create_window(NAME, url, width=1280, height=820, min_size=(420, 500))
        webview.start()
    else:
        webbrowser.open(url)
        message("The library is open in your browser.\n\nPress OK here to close it.")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        message(f"The library could not start.\n\n{error}", 0x10)
        sys.exit(1)
