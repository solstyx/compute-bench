"""Customer API example without /work, /stats or Java parameters."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os

DATA = bytearray(b"customer-data-v1" * 4096)


class Handler(BaseHTTPRequestHandler):
    def respond(self, status, value):
        data = json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/healthz":
            self.respond(200, {"ok": True})
        elif self.path == "/dataset/status":
            self.respond(200, {"loaded": True, "version": "fixture-v1", "bytes": len(DATA)})
        else:
            self.respond(404, {"code": 404})

    def do_POST(self):
        try:
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            valid = request.get("dataset") == "fixture-v1"
            self.respond(200, {"code": 0 if valid else 42, "result": sum(DATA[:128]) if valid else None})
        except (ValueError, TypeError):
            self.respond(400, {"code": 400})

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("PORT", 8080))), Handler).serve_forever()
