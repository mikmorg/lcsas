"""A read-only stand-in for an S3 bucket, for tests.

It serves the folders under a root as buckets: GET and HEAD of an object
(also a range of one), and the list of objects.  Every write is refused, as
a read-only key's would be.  It does not check the signature of a request.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from xml.sax.saxutils import escape

_NS = 'xmlns="http://s3.amazonaws.com/doc/2006-03-01/"'
_WHEN = "2027-01-01T00:00:00.000Z"


class FakeS3:
    """What was asked of the server, and its address."""

    def __init__(self, url: str) -> None:
        self.url = url
        #: The keys read with GET, in order, one for each request.
        self.reads: list[str] = []
        #: The writes that were asked for and refused.
        self.refused: list[str] = []


def _handler(root: Path, seen: list[FakeS3]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def _send(self, code: int, body: bytes,
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _error(self, code: int, name: str) -> None:
            self._send(code, f"<Error><Code>{name}</Code></Error>".encode(),
                       {"Content-Type": "application/xml"})

        def _list(self, bucket: Path, prefix: str) -> None:
            keys = sorted(p.relative_to(bucket).as_posix()
                          for p in bucket.rglob("*") if p.is_file())
            rows = "".join(
                f"<Contents><Key>{escape(k)}</Key>"
                f"<LastModified>{_WHEN}</LastModified>"
                f"<Size>{(bucket / k).stat().st_size}</Size></Contents>"
                for k in keys if k.startswith(prefix))
            self._send(200, (
                f"<ListBucketResult {_NS}><Name>{escape(bucket.name)}</Name>"
                f"<Prefix>{escape(prefix)}</Prefix>"
                f"<IsTruncated>false</IsTruncated>{rows}</ListBucketResult>"
            ).encode(), {"Content-Type": "application/xml"})

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            query = parse_qs(url.query, keep_blank_values=True)
            bucket, _, key = unquote(url.path).lstrip("/").partition("/")
            if "location" in query:
                self._send(200, f"<LocationConstraint {_NS}/>".encode())
                return
            if not key:
                self._list(root / bucket, query.get("prefix", [""])[0])
                return
            path = root / bucket / key
            if not path.is_file():
                self._error(404, "NoSuchKey")
                return
            data = path.read_bytes()
            headers = {"ETag": '"x"', "Accept-Ranges": "bytes",
                       "Last-Modified": "Fri, 01 Jan 2027 00:00:00 GMT"}
            code, size = 200, len(data)
            if asked := self.headers.get("Range"):
                first, _, last = asked.removeprefix("bytes=").partition("-")
                start, end = int(first), int(last) if last else size - 1
                data = data[start:end + 1]
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
                code = 206
            if self.command == "GET":
                seen[0].reads.append(key)
            self._send(code, data, headers)

        do_HEAD = do_GET  # noqa: N815

        def do_PUT(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen[0].refused.append(f"{self.command} {self.path}")
            self._error(403, "AccessDenied")

        do_POST = do_DELETE = do_PUT  # noqa: N815

    return Handler


@contextmanager
def fake_s3(root: Path) -> Iterator[FakeS3]:
    """Serve the folders under *root* as read-only buckets."""
    seen: list[FakeS3] = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(root, seen))
    seen.append(FakeS3(f"http://127.0.0.1:{server.server_address[1]}"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield seen[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
