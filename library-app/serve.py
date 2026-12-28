"""Serve the library on this computer: PYTHONPATH=.. python3 serve.py [port]"""

import os
import sys
from contextlib import suppress
from pathlib import Path
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from library.app import Library

DATA = Path("../data")


class Server(ThreadingMixIn, WSGIServer):
    """A thread for each connection, since a browser opens some it leaves idle."""

    daemon_threads = True


class Handler(WSGIRequestHandler):
    timeout = 30  # seconds, for a connection that says nothing


def hold(folder: Path) -> int | None:
    """Keep the folder for this server, since two would write over each other.
    The hold ends with the program, however it stops."""
    if not folder.exists():
        sys.exit("There is no library yet. Run python3 create.py first.")
    if sys.platform == "win32":  # it has no flock, so nothing checks there
        return None
    import fcntl

    held = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(held)
        sys.exit("The library is already open, from another serve.py.")
    return held


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    hold(DATA)
    try:
        server = make_server("127.0.0.1", port, Library(DATA), Server, Handler)
    except OSError as error:
        sys.exit(f"Port {port}: {error.strerror}. Try python3 serve.py {port + 1}")
    print(f"The library is open at http://127.0.0.1:{port}")
    with server, suppress(KeyboardInterrupt):
        server.serve_forever()


if __name__ == "__main__":
    main()
