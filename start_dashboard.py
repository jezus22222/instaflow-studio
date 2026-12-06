"""
InstaFlow Studio - Cross-Platform Launcher
Starts the FastAPI backend (UGC Studio + 24/7 Stream Clipping Watcher + Multi-Account IG Publisher)
and opens the dashboard in the local browser when running interactively on desktop.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import config  # noqa: E402

HOST = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000"))
BROWSER_HOST = "127.0.0.1" if HOST in ("0.0.0.0", "::", "") else HOST
DASHBOARD_URL = f"http://{BROWSER_HOST}:{PORT}"


def print_banner() -> None:
    profile = os.environ.get("INSTAFLOW_PROFILE", "lite").strip().lower() or "lite"
    banner = f"""
======================================================================
  InstaFlow Studio - Multi-Account IG UGC & Stream Clipper ({profile})
======================================================================
  * Modes per Instagram Account:
      - UGC Posting Studio (Upload/Compile 9:16 Reels, Gemini AI UGC)
      - 24/7 Stream & Video Clipper (YouTube, Twitch, Kick -> IG Reels)
      - Direct Meta Graph API & Composio Multi-Account Publishing

  * Dashboard URL: {DASHBOARD_URL}
======================================================================
"""
    print(banner, flush=True)


def _should_open_browser() -> bool:
    no_browser = os.environ.get("NO_BROWSER", "").strip().lower()
    if no_browser in ("1", "true", "yes", "on"):
        return False
    if os.path.exists("/.dockerenv"):
        return False
    if sys.platform.startswith("linux") and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        return False
    return True


def launch_browser() -> None:
    if not _should_open_browser():
        return
    for _ in range(40):
        time.sleep(0.4)
        try:
            req = urllib.request.Request(f"{DASHBOARD_URL}/api/health")
            with urllib.request.urlopen(req, timeout=1) as resp:
                if resp.status == 200:
                    print(f"\n[Launcher] Studio is ready at {DASHBOARD_URL}\n", flush=True)
                    webbrowser.open(DASHBOARD_URL)
                    return
        except Exception:
            pass


def _is_port_busy(port: int) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False


def main() -> None:
    os.chdir(BASE_DIR)
    config.ensure_data_dirs()
    print_banner()

    if _is_port_busy(PORT):
        print(f"[Launcher] Notice: port {PORT} already appears in use.", flush=True)

    threading.Thread(target=launch_browser, daemon=True).start()

    if sys.platform == "win32":
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    import uvicorn
    uvicorn.run(
        "dashboard_app:app",
        host=HOST,
        port=PORT,
        app_dir=BASE_DIR,
        reload=False,
        log_level="info",
    )


if __name__ == "__main__":
    main()
