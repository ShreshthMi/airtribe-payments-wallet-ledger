"""Tiny same-origin server for the demo recording.

Serves demo.html at / and reverse-proxies /api/* -> http://localhost:8000/* unchanged
(method, headers, body in; status, headers, body out). Nothing is rewritten or mocked.
Also serves the captured stampede output at /stampede.txt.
"""
import http.client
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
UPSTREAM_HOST, UPSTREAM_PORT = "localhost", 8000
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "host",
       "proxy-authorization", "proxy-authenticate", "content-length"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, status, body: bytes, ctype: str, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _static(self):
        path = self.path.split("?")[0]
        files = {"/": ("demo.html", "text/html; charset=utf-8"),
                 "/stampede.txt": ("stampede_output.txt", "text/plain; charset=utf-8"),
                 "/stampede_time.txt": ("stampede_time.txt", "text/plain; charset=utf-8")}
        if path not in files:
            return self._send(404, b"not found", "text/plain")
        name, ctype = files[path]
        fp = os.path.join(HERE, name)
        if not os.path.exists(fp):
            return self._send(404, b"not found", "text/plain")
        with open(fp, "rb") as f:
            self._send(200, f.read(), ctype)

    def _proxy(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None
        fwd = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
        if body is not None:
            fwd["Content-Length"] = str(len(body))
        conn = http.client.HTTPConnection(UPSTREAM_HOST, UPSTREAM_PORT, timeout=120)
        try:
            conn.request(self.command, self.path[len("/api"):] or "/", body=body, headers=fwd)
            r = conn.getresponse()
            data = r.read()
            self.send_response(r.status, r.reason)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        finally:
            conn.close()

    def _route(self):
        if self.path.startswith("/api/"):
            return self._proxy()
        if self.command == "GET":
            return self._static()
        self._send(405, b"method not allowed", "text/plain")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _route


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8100), H).serve_forever()
