"""Local preview & interactive server for AI Info Hub (Desktop + LAN Android PWA testing).

Serves the exact same static frontend/ bundle that deploys to GitHub Pages, plus optional
local live APIs (/api/status, /api/keywords, /api/refresh, /api/translate) so users can
preview, edit keywords, and test on Android over Wi-Fi before pushing to GitHub.
"""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import socket
import threading
import time
from urllib.parse import urlparse

from collector import (
    DATA_DIR,
    FRONTEND_DIR,
    FRONTEND_FEED_JSON,
    enrich_pending,
    enrich_single_item,
    export_static_outputs,
    init_db,
    load_config,
    open_db,
    run_collection,
    save_config,
)

USER_STATE_PATH = DATA_DIR / "user_state.json"
EXTRACT_QUEUE_PATH = DATA_DIR / "extract_queue.json"
REFRESH_LOCK = threading.Lock()
WAKE_TRANSLATE = threading.Event()


def _load_user_state() -> dict:
    if not USER_STATE_PATH.exists():
        return {"bookmarks": [], "extract_ids": []}
    try:
        return json.loads(USER_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"bookmarks": [], "extract_ids": []}


def _save_user_state(bookmarks: list[str], extract_ids: list[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USER_STATE_PATH.write_text(
        json.dumps({"bookmarks": bookmarks, "extract_ids": extract_ids}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    # Also write a clean structured extract_queue.json so a future writing/extraction Agent can read it directly
    if FRONTEND_FEED_JSON.exists():
        try:
            feed = json.loads(FRONTEND_FEED_JSON.read_text(encoding="utf-8"))
            id_set = set(extract_ids)
            queued = [
                {
                    "id": it["id"],
                    "title_zh": it.get("title_zh", ""),
                    "title_orig": it.get("title", ""),
                    "source_name": it.get("feed_name", ""),
                    "source_url": it.get("source_url", ""),
                    "published": it.get("published", ""),
                    "category": it.get("category", ""),
                    "heat_score": it.get("heat_score", 0),
                    "meta": it.get("meta", {}),
                    "summary_zh": it.get("summary_zh", ""),
                    "content_html_zh": it.get("content_html_zh", ""),
                }
                for it in feed.get("items", [])
                if it.get("id") in id_set
            ]
            EXTRACT_QUEUE_PATH.write_text(
                json.dumps({"count": len(queued), "items": queued}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass


def get_lan_ip() -> str:
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _safe_frontend_path(url_path: str) -> Path | None:
    rel = url_path.lstrip("/")
    if not rel:
        rel = "index.html"
    candidate = (FRONTEND_DIR / rel).resolve()
    try:
        candidate.relative_to(FRONTEND_DIR.resolve())
    except ValueError:
        return None
    if candidate.is_dir():
        candidate = candidate / "index.html"
    return candidate if candidate.exists() else None


class HubHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            return json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return {}

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/mode":
            cfg = load_config()
            ustate = _load_user_state()
            self._send(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                json.dumps(
                    {
                        "mode": "local",
                        "lan_url": f"http://{get_lan_ip()}:{cfg.get('server_port', 8780)}",
                        "custom_keywords": cfg.get("custom_keywords", []),
                        "user_state": ustate,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
            return

        target = _safe_frontend_path(parsed.path)
        if not target:
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")
            return

        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".webmanifest":
            ctype = "application/manifest+json; charset=utf-8"
        elif target.suffix in (".js", ".mjs"):
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".json":
            ctype = "application/json; charset=utf-8"
        elif target.suffix == ".svg":
            ctype = "image/svg+xml"
        elif not ctype:
            ctype = "application/octet-stream"
        elif ctype.startswith("text/"):
            ctype = f"{ctype}; charset=utf-8"

        self._send(HTTPStatus.OK, ctype, target.read_bytes())

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        body = self._read_json_body()

        if parsed.path == "/api/refresh":
            with REFRESH_LOCK:
                summary = run_collection(drain_all=False)
            WAKE_TRANSLATE.set()
            self._send(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                json.dumps(summary, ensure_ascii=False).encode("utf-8"),
            )
            return

        if parsed.path == "/api/translate":
            item_id = str(body.get("id", "")).strip()
            if not item_id:
                self._send(HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", b'{"error":"missing id"}')
                return
            result = enrich_single_item(item_id)
            if not result:
                self._send(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not found"}')
                return
            self._send(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                json.dumps(result, ensure_ascii=False).encode("utf-8"),
            )
            return

        if parsed.path == "/api/state":
            bookmarks = [str(x) for x in (body.get("bookmarks") or [])]
            extract_ids = [str(x) for x in (body.get("extract_ids") or [])]
            _save_user_state(bookmarks, extract_ids)
            self._send(HTTPStatus.OK, "application/json; charset=utf-8", b'{"ok":true}')
            return

        if parsed.path == "/api/keywords/add":
            short = str(body.get("short", "")).strip()[:2]
            name = str(body.get("name", "")).strip()
            query = str(body.get("query", name)).strip()
            if not name or not query:
                self._send(HTTPStatus.BAD_REQUEST, "application/json; charset=utf-8", b'{"error":"missing keyword"}')
                return
            if not short:
                short = name[:2]
            cfg = load_config()
            kws = cfg.setdefault("custom_keywords", [])
            slug = re.sub(r"[^a-z0-9]+", "_", query.lower()).strip("_")[:24] or str(int(time.time()))
            kid = f"kw_{slug}_{int(time.time()) % 10000}"
            kws.append(
                {
                    "id": kid,
                    "short": short,
                    "name": name,
                    "query": query,
                    "type": "custom",
                    "sort": "heat",
                    "enabled": True,
                    "description": f"关键词主动追踪：{query}",
                }
            )
            save_config(cfg)
            threading.Thread(target=_bg_refresh_once, daemon=True).start()
            self._send(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                json.dumps({"ok": True, "custom_keywords": kws}, ensure_ascii=False).encode("utf-8"),
            )
            return

        if parsed.path == "/api/keywords/delete":
            kid = str(body.get("id", "")).strip()
            cfg = load_config()
            kws = cfg.get("custom_keywords", [])
            cfg["custom_keywords"] = [k for k in kws if not (k.get("id") == kid and k.get("type") == "custom")]
            save_config(cfg)
            conn = open_db()
            init_db(conn)
            export_static_outputs(conn, cfg)
            conn.close()
            self._send(
                HTTPStatus.OK,
                "application/json; charset=utf-8",
                json.dumps({"ok": True, "custom_keywords": cfg["custom_keywords"]}, ensure_ascii=False).encode("utf-8"),
            )
            return

        self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not Found")


def _bg_refresh_once() -> None:
    with REFRESH_LOCK:
        run_collection(drain_all=False)
    WAKE_TRANSLATE.set()


def _translation_worker() -> None:
    time.sleep(2)
    while True:
        WAKE_TRANSLATE.clear()
        try:
            cfg = load_config()
            conn = open_db()
            init_db(conn)
            while True:
                proc, _ = enrich_pending(conn, cfg, batch_size=20)
                if proc > 0:
                    export_static_outputs(conn, cfg)
                if proc == 0:
                    break
                time.sleep(0.4)
            conn.close()
        except Exception as exc:
            print(f"[translator] {exc}", flush=True)
        WAKE_TRANSLATE.wait(timeout=60)


def main() -> None:
    cfg = load_config()
    host = cfg.get("server_host", "0.0.0.0")
    port = int(cfg.get("server_port", 8780))

    if not FRONTEND_FEED_JSON.exists():
        print("首次启动，正在准备初始数据...", flush=True)
        threading.Thread(target=_bg_refresh_once, daemon=True).start()

    threading.Thread(target=_translation_worker, daemon=True).start()

    lan = get_lan_ip()
    server = ThreadingHTTPServer((host, port), HubHandler)
    print(f"AI 情报站（本机访问）: http://127.0.0.1:{port}", flush=True)
    print(f"AI 情报站（手机同 Wi-Fi 访问）: http://{lan}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
