# Copyright (c) 2026 khai.le (khailhust)
# SPDX-License-Identifier: MIT
"""Local web dashboard server for monitoring and controlling Google Colab runtimes."""

from __future__ import annotations

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from typing import Any
from urllib.parse import parse_qs, urlparse

from collector import (
    ColabTelemetryCollector,
    MAX_INLINE_DOWNLOAD_BYTES,
    STATIC_DIR,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("colab-monitor")


def make_handler(collector: ColabTelemetryCollector):
    class MonitorHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Any) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path in ("/", "/index.html"):
                body = (STATIC_DIR / "index.html").read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/snapshot":
                self._send_json(HTTPStatus.OK, collector.get_snapshot())
                return

            if parsed.path == "/api/refresh":
                self._send_json(HTTPStatus.OK, collector.refresh_once())
                return

            if parsed.path == "/api/files":
                ep = (qs.get("endpoint") or [""])[0]
                path = (qs.get("path") or ["content"])[0]
                if not ep:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.list_files(ep, path))
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if parsed.path == "/api/file-preview":
                ep = (qs.get("endpoint") or [""])[0]
                path = (qs.get("path") or [""])[0]
                if not ep or not path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and path required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.preview_file(ep, path))
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/file-download":
                ep = (qs.get("endpoint") or [""])[0]
                path = (qs.get("path") or [""])[0]
                if not ep or not path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and path required"})
                    return
                try:
                    name, mime, raw = collector.fetch_file_bytes(ep, path, MAX_INLINE_DOWNLOAD_BYTES)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Disposition", f'attachment; filename="{name}"')
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/file-tail":
                ep = (qs.get("endpoint") or [""])[0]
                path = (qs.get("path") or [""])[0]
                lines = int((qs.get("lines") or ["120"])[0])
                if not ep or not path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and path required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.tail_file(ep, path, lines))
                except (ValueError, IsADirectoryError, FileNotFoundError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                except Exception as exc:
                    logger.warning("file-tail failed for %s: %s", path, exc)
                    self._send_json(HTTPStatus.BAD_GATEWAY, {"error": str(exc)})
                return

            if parsed.path == "/api/processes":
                ep = (qs.get("endpoint") or [""])[0]
                if not ep:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.list_processes(ep))
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/api/config":
                collector.set_config(self._read_json())
                self._send_json(HTTPStatus.OK, collector.get_snapshot())
                return

            if parsed.path == "/api/reset-budget":
                self._send_json(HTTPStatus.OK, collector.reset_budget_baseline())
                return

            if parsed.path == "/api/new":
                body = self._read_json()
                try:
                    snap = collector.create_session(
                        session_name=body.get("session_name"),
                        gpu=body.get("gpu"),
                        tpu=body.get("tpu"),
                        high_mem=bool(body.get("high_mem")),
                    )
                    self._send_json(HTTPStatus.OK, snap)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/stop":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                if not endpoint:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.stop_endpoint(endpoint))
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if parsed.path == "/api/restart-kernel":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                kernel_id = body.get("kernel_id")
                if not endpoint:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint required"})
                    return
                try:
                    self._send_json(HTTPStatus.OK, collector.restart_kernels(endpoint, kernel_id))
                except Exception as exc:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            if parsed.path == "/api/file-upload":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                filename = (body.get("filename") or "").strip()
                content_b64 = body.get("content_b64") or ""
                if not endpoint or not filename:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and filename required"})
                    return
                try:
                    self._send_json(
                        HTTPStatus.OK,
                        collector.upload_file(endpoint, body.get("dir_path") or "content", filename, content_b64),
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/file-mkdir":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                folder_name = (body.get("folder_name") or "").strip()
                if not endpoint or not folder_name:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and folder_name required"})
                    return
                try:
                    self._send_json(
                        HTTPStatus.OK,
                        collector.make_dir(endpoint, body.get("dir_path") or "content", folder_name),
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/file-delete":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                path = (body.get("path") or "").strip()
                if not endpoint or not path:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and path required"})
                    return
                try:
                    collector.delete_path(endpoint, path)
                    self._send_json(HTTPStatus.OK, {"ok": True})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if parsed.path == "/api/process-kill":
                body = self._read_json()
                endpoint = (body.get("endpoint") or "").strip()
                pid = int(body.get("pid") or 0)
                force = bool(body.get("force"))
                if not endpoint or pid <= 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "endpoint and valid pid required"})
                    return
                try:
                    res = collector.kill_process(endpoint, pid, force=force)
                    self._send_json(HTTPStatus.OK, res)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return MonitorHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="Google Colab Resource Monitor UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--interval", type=float, default=3.0)
    args = parser.parse_args()

    collector = ColabTelemetryCollector(default_interval=args.interval)
    collector.start()

    server = ThreadingHTTPServer((args.host, args.port), make_handler(collector))
    logger.info("Colab Resource Monitor running at http://%s:%d", args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        collector.stop()
        server.server_close()


if __name__ == "__main__":
    main()
