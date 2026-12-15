#!/usr/bin/env python3
"""Мини-серверы для теста health-чекера (не для продакшена).

usage: _http_fixture.py target|proxy

target — отвечает 200 на /health и 404 на остальное;
proxy  — отвечает 400 на любой запрос (имитация корпоративного прокси,
         который не пропускает запросы к 127.0.0.1).

Порт 0 → ОС выбирает свободный; фактический порт печатается в stdout.
"""

import sys
from http.server import BaseHTTPRequestHandler, HTTPServer


class Target(BaseHTTPRequestHandler):
    def do_GET(self):
        status = 200 if self.path == "/health" else 404
        body = b'{"status":"ok"}' if status == 200 else b"not found"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Proxy(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"proxy refuses localhost"
        self.send_response(400)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode not in {"target", "proxy"}:
        sys.exit(f"usage: {sys.argv[0]} target|proxy")

    server = HTTPServer(("127.0.0.1", 0), Target if mode == "target" else Proxy)
    print(server.server_address[1], flush=True)
    server.serve_forever()
