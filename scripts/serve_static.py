"""Serve web/ as plain static files, with HTTP Range support for the launch film.

`python3 -m http.server` ignores Range headers, so browsers abort the full-file video download
mid-stream (BrokenPipeError in the log) and seeking in the film does not work. This server answers
Range requests with 206 Partial Content and treats a client hanging up as normal.

The /api/* routes 404 here by design: the pages fall back to the static data in web/data/.
Use `make web` for the real API server.

    python3 scripts/serve_static.py [--port 8000] [--dir web]
"""

from __future__ import annotations

import argparse
import os
import re
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")
CHUNK = 64 * 1024


class RangeHandler(SimpleHTTPRequestHandler):
    def send_head(self):
        self._range = None
        header = self.headers.get("Range")
        path = self.translate_path(self.path)
        if not header or os.path.isdir(path) or not os.path.isfile(path):
            return super().send_head()

        size = os.path.getsize(path)
        m = RANGE_RE.match(header.strip())
        if not m or (not m.group(1) and not m.group(2)):
            return super().send_head()
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        else:  # suffix range: the last N bytes
            start = max(0, size - int(m.group(2)))
            end = size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        f = open(path, "rb")
        f.seek(start)
        self._range = (start, end)
        self.send_response(HTTPStatus.PARTIAL_CONTENT)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        return f

    def end_headers(self):
        if not getattr(self, "_range", None):
            self.send_header("Accept-Ranges", "bytes")
        super().end_headers()

    def copyfile(self, source, outputfile):
        try:
            if getattr(self, "_range", None):
                remaining = self._range[1] - self._range[0] + 1
                while remaining > 0:
                    buf = source.read(min(CHUNK, remaining))
                    if not buf:
                        break
                    outputfile.write(buf)
                    remaining -= len(buf)
            else:
                super().copyfile(source, outputfile)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the browser stopped reading (seek, pause, tab closed): not an error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--dir", default=os.path.join(os.path.dirname(__file__), "..", "web"))
    args = parser.parse_args()
    handler = partial(RangeHandler, directory=os.path.abspath(args.dir))
    with ThreadingHTTPServer((args.bind, args.port), handler) as httpd:
        print(f"Serving {os.path.abspath(args.dir)} at http://{args.bind}:{args.port}/")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
