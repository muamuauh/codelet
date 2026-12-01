"""Launch the codelet web GUI:

    python -m codelet.web            # starts the server and opens your browser
    python -m codelet.web --no-open  # don't open a browser
    python -m codelet.web --port 9000
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _open_when_ready(url: str, host: str, port: int) -> None:
    """Wait (up to ~5s) for the server to accept connections, then open a browser."""
    probe = "127.0.0.1" if host in ("0.0.0.0", "") else host
    for _ in range(50):
        try:
            with socket.create_connection((probe, port), timeout=0.3):
                break
        except OSError:
            time.sleep(0.1)
    webbrowser.open(url)


def main(argv: list[str] | None = None) -> int:
    # Ensure stdout/stderr never raise GBK UnicodeEncodeError on Windows pipes.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    p = argparse.ArgumentParser(prog="codelet.web", description="codelet web GUI")
    p.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1, local-only).")
    p.add_argument("--port", type=int, default=8000, help="Bind port (default 8000).")
    p.add_argument("--workspace", default="", help="Initial working directory.")
    p.add_argument("--no-open", dest="open", action="store_false",
                   help="Do not open a browser window on startup.")
    p.set_defaults(open=True)
    args = p.parse_args(argv)

    if args.workspace:
        wp = Path(args.workspace).expanduser()
        if wp.is_dir():
            os.chdir(str(wp))

    try:
        import uvicorn
    except ImportError:
        print("The web GUI needs extra deps. Install with:\n"
              "  pip install -e \".[web]\"", file=sys.stderr)
        return 1

    from .server import create_app

    desktop_token = os.environ.get("CODELET_DESKTOP_TOKEN", "").strip() or None
    show_host = "127.0.0.1" if args.host in ("0.0.0.0", "") else args.host
    url = f"http://{show_host}:{args.port}"
    print(f"codelet web GUI -> {url}  (Ctrl-C to stop)", flush=True)
    if args.open and not desktop_token:
        threading.Thread(target=_open_when_ready, args=(url, args.host, args.port),
                         daemon=True).start()
    uvicorn.run(
        create_app(desktop_token=desktop_token),
        host=args.host,
        port=args.port,
        log_level="warning",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
