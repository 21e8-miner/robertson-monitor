"""Local HTTP server and REST API for Robertson Monitor."""

from __future__ import annotations

from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np

from .analytics import validate_issuer_inputs_csv
from .config import ISSUER_INPUT_COLUMNS, ISSUER_INPUTS_PATH, NY_TZ, STATIC_DIR
from .engine import MonitorEngine

_STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
}

_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'"
)


def serialize_json(payload: Any) -> bytes:
    """Serialize state strictly without NaN/Infinity tokens."""
    return json.dumps(
        payload,
        allow_nan=False,
        default=lambda v: bool(v) if isinstance(v, np.bool_) else str(v),
    ).encode("utf-8")


def _allowed_origins(port: int) -> set[str]:
    return {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
    }


def make_handler(engine: MonitorEngine, static_dir: Path = STATIC_DIR) -> type[BaseHTTPRequestHandler]:
    """Bind a BaseHTTPRequestHandler subclass to a MonitorEngine instance."""

    class DashboardHandler(BaseHTTPRequestHandler):
        def _send_bytes(
            self,
            body: bytes,
            content_type: str,
            status_code: int = 200,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _CSP_HEADER)
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _check_local_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            return origin in _allowed_origins(self.server.server_port)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/state":
                body = serialize_json(engine.get_state())
                self._send_bytes(body, "application/json; charset=utf-8")
                return

            if path == "/api/export":
                state = engine.get_state()
                stamp = datetime.now(NY_TZ).strftime("%Y%m%d-%H%M%S")
                body = json.dumps(
                    state,
                    indent=2,
                    allow_nan=False,
                    default=lambda v: bool(v) if isinstance(v, np.bool_) else str(v),
                ).encode("utf-8")
                self._send_bytes(
                    body,
                    "application/json; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": f'attachment; filename="robertson-snapshot-{stamp}.json"'
                    },
                )
                return

            if path == "/api/merton/template":
                csv_header = ",".join(ISSUER_INPUT_COLUMNS) + "\n"
                self._send_bytes(
                    csv_header.encode("utf-8"),
                    "text/csv; charset=utf-8",
                    extra_headers={
                        "Content-Disposition": 'attachment; filename="issuer_inputs.csv"'
                    },
                )
                return

            if path == "/":
                index_file = static_dir / "index.html"
                if not index_file.exists():
                    self.send_error(500, "Dashboard UI missing")
                    return
                self._send_bytes(index_file.read_bytes(), "text/html; charset=utf-8")
                return

            if path in ("/styles.css", "/app.js") or path.startswith("/static/"):
                rel = path.removeprefix("/static/").lstrip("/")
                if "/" in rel or "\\" in rel or ".." in rel:
                    self.send_error(403)
                    return
                target = (static_dir / rel).resolve()
                try:
                    target.relative_to(static_dir.resolve())
                except ValueError:
                    self.send_error(403)
                    return
                if not target.is_file():
                    self.send_error(404)
                    return
                mime = _STATIC_MIME.get(target.suffix.lower(), "application/octet-stream")
                self._send_bytes(target.read_bytes(), mime)
                return

            self.send_error(404)

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_local_origin():
                self.send_error(403, "Cross-origin POST rejected")
                return

            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/api/refresh":
                qs = parse_qs(parsed.query)
                force = qs.get("force", ["0"])[0] in ("1", "true", "yes")
                accepted, message = engine.request_refresh(force=force)
                code = 202 if accepted else 429
                self._send_bytes(
                    serialize_json({"accepted": accepted, "message": message, "force": force}),
                    "application/json; charset=utf-8",
                    status_code=code,
                )
                return

            if path == "/api/merton/validate":
                length = int(self.headers.get("Content-Length") or "0")
                if length > 512_000:
                    self.send_error(413, "CSV payload too large")
                    return
                if length > 0:
                    csv_text = self.rfile.read(length).decode("utf-8", errors="replace")
                else:
                    csv_path = engine.issuer_csv_path or ISSUER_INPUTS_PATH
                    if not csv_path.exists():
                        self._send_bytes(
                            serialize_json(
                                {
                                    "ok": False,
                                    "exists": False,
                                    "total_rows": 0,
                                    "valid_rows": 0,
                                    "covered_symbols": [],
                                    "issues": ["issuer_inputs.csv not found"],
                                }
                            ),
                            "application/json; charset=utf-8",
                        )
                        return
                    csv_text = csv_path.read_text(encoding="utf-8")
                report = validate_issuer_inputs_csv(csv_text)
                self._send_bytes(serialize_json(report), "application/json; charset=utf-8")
                return

            self.send_error(404)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    return DashboardHandler


def create_server(
    engine: MonitorEngine,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to host:port."""
    return ThreadingHTTPServer((host, port), make_handler(engine))
