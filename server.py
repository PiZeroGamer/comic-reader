#!/usr/bin/env python3
"""Lightweight local comic book & video reader server for Raspberry Pi."""

import json
import mimetypes
import os
import re
import urllib.parse
import zipfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMICS_DIR = Path(os.environ.get("COMICS_DIR", "/home/YOUR_USER/comics")).resolve()
STATIC_DIR = Path(__file__).resolve().parent / "static"
PORT = int(os.environ.get("PORT", "8088"))
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp"}
VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".ogv"}
ARCHIVE_EXTS = {".zip", ".cbz"}
CHUNK_SIZE = 1024 * 1024  # 1 MB

VIDEO_MIMES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".avi": "video/x-msvideo",
    ".ogv": "video/ogg",
}


def natural_key(text: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", text)]


def safe_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "Yeni_Klasor"


def guess_mime(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in VIDEO_MIMES:
        return VIDEO_MIMES[ext]
    mime, _ = mimetypes.guess_type(path)
    return mime or "application/octet-stream"


def load_custom_order(comic_dir: Path) -> list[str] | None:
    order_file = comic_dir / "order.json"
    if order_file.is_file():
        try:
            data = json.loads(order_file.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data]
        except Exception:
            pass
    return None


def sort_items(names: list[str], custom_order: list[str] | None = None) -> list[str]:
    if not custom_order:
        return sorted(names, key=natural_key)
    rank = {name: i for i, name in enumerate(custom_order)}
    return sorted(names, key=lambda n: (0, rank[n]) if n in rank else (1, natural_key(n)))


def list_comics() -> list[dict]:
    COMICS_DIR.mkdir(parents=True, exist_ok=True)
    items = []

    for entry in sorted(COMICS_DIR.iterdir(), key=lambda p: natural_key(p.name)):
        if entry.name.startswith("."):
            continue

        if entry.is_dir():
            pages = [
                f.name
                for f in entry.iterdir()
                if f.is_file() and f.suffix.lower() in IMAGE_EXTS
            ]
            videos = sorted(
                [
                    f.name
                    for f in entry.iterdir()
                    if f.is_file() and f.suffix.lower() in VIDEO_EXTS
                ],
                key=natural_key,
            )
            if not pages and not videos:
                continue

            pages = sort_items(pages, load_custom_order(entry))
            comic_id = urllib.parse.quote(f"dir:{entry.name}", safe="")
            kind = "video" if (videos and not pages) else ("mixed" if videos else "folder")
            items.append({
                "id": comic_id,
                "raw_id": f"dir:{entry.name}",
                "title": entry.name,
                "kind": kind,
                "page_count": len(pages),
                "video_count": len(videos),
                "cover_url": f"/api/page/{comic_id}/0" if pages else None,
                "pages": [
                    {"name": name, "url": f"/api/page/{comic_id}/{i}"}
                    for i, name in enumerate(pages)
                ],
                "videos": [
                    {
                        "name": name,
                        "url": f"/api/video/{comic_id}/{i}",
                        "size": (entry / name).stat().st_size,
                    }
                    for i, name in enumerate(videos)
                ],
            })

        elif entry.is_file() and entry.suffix.lower() in ARCHIVE_EXTS:
            try:
                with zipfile.ZipFile(entry, "r") as zf:
                    pages = [
                        info.filename
                        for info in zf.infolist()
                        if not info.is_dir()
                        and Path(info.filename).suffix.lower() in IMAGE_EXTS
                        and not Path(info.filename).name.startswith(".")
                    ]
                if not pages:
                    continue
                pages = sort_items(pages)
                comic_id = urllib.parse.quote(f"zip:{entry.name}", safe="")
                items.append({
                    "id": comic_id,
                    "raw_id": f"zip:{entry.name}",
                    "title": entry.stem,
                    "kind": "archive",
                    "page_count": len(pages),
                    "video_count": 0,
                    "cover_url": f"/api/page/{comic_id}/0",
                    "pages": [
                        {"name": Path(name).name, "url": f"/api/page/{comic_id}/{i}"}
                        for i, name in enumerate(pages)
                    ],
                    "videos": [],
                })
            except Exception:
                continue

        elif entry.is_file() and entry.suffix.lower() in VIDEO_EXTS:
            comic_id = urllib.parse.quote(f"vfile:{entry.name}", safe="")
            items.append({
                "id": comic_id,
                "raw_id": f"vfile:{entry.name}",
                "title": entry.stem,
                "kind": "video",
                "page_count": 0,
                "video_count": 1,
                "cover_url": None,
                "pages": [],
                "videos": [
                    {
                        "name": entry.name,
                        "url": f"/api/video/{comic_id}/0",
                        "size": entry.stat().st_size,
                    }
                ],
            })

    loose = [
        f.name
        for f in COMICS_DIR.iterdir()
        if f.is_file() and f.suffix.lower() in IMAGE_EXTS
    ]
    if loose:
        loose = sort_items(loose, load_custom_order(COMICS_DIR))
        comic_id = urllib.parse.quote("root:all", safe="")
        items.append({
            "id": comic_id,
            "raw_id": "root:all",
            "title": "Genel",
            "kind": "folder",
            "page_count": len(loose),
            "video_count": 0,
            "cover_url": f"/api/page/{comic_id}/0",
            "pages": [
                {"name": name, "url": f"/api/page/{comic_id}/{i}"}
                for i, name in enumerate(loose)
            ],
            "videos": [],
        })

    return items


def resolve_page(raw_id: str, page_index: int) -> tuple[bytes, str] | None:
    if raw_id.startswith("dir:"):
        folder_name = raw_id[4:]
        target_dir = (COMICS_DIR / folder_name).resolve()
        if target_dir.parent != COMICS_DIR or not target_dir.is_dir():
            return None
        pages = [
            f.name
            for f in target_dir.iterdir()
            if f.is_file() and f.suffix.lower() in IMAGE_EXTS
        ]
        pages = sort_items(pages, load_custom_order(target_dir))
        if not (0 <= page_index < len(pages)):
            return None
        file_path = target_dir / pages[page_index]
        return file_path.read_bytes(), guess_mime(str(file_path))

    if raw_id.startswith("zip:"):
        zip_name = raw_id[4:]
        zip_path = (COMICS_DIR / zip_name).resolve()
        if zip_path.parent != COMICS_DIR or not zip_path.is_file():
            return None
        with zipfile.ZipFile(zip_path, "r") as zf:
            pages = [
                info.filename
                for info in zf.infolist()
                if not info.is_dir()
                and Path(info.filename).suffix.lower() in IMAGE_EXTS
                and not Path(info.filename).name.startswith(".")
            ]
            pages = sort_items(pages)
            if not (0 <= page_index < len(pages)):
                return None
            member = pages[page_index]
            return zf.read(member), guess_mime(member)

    if raw_id == "root:all":
        pages = [
            f.name
            for f in COMICS_DIR.iterdir()
            if f.is_file() and f.suffix.lower() in IMAGE_EXTS
        ]
        pages = sort_items(pages, load_custom_order(COMICS_DIR))
        if not (0 <= page_index < len(pages)):
            return None
        file_path = COMICS_DIR / pages[page_index]
        return file_path.read_bytes(), guess_mime(str(file_path))

    return None


def resolve_video_path(raw_id: str, video_index: int) -> Path | None:
    if raw_id.startswith("vfile:"):
        if video_index != 0:
            return None
        file_path = (COMICS_DIR / raw_id[6:]).resolve()
        if file_path.parent != COMICS_DIR or not file_path.is_file():
            return None
        return file_path

    if raw_id.startswith("dir:"):
        target_dir = (COMICS_DIR / raw_id[4:]).resolve()
        if target_dir.parent != COMICS_DIR or not target_dir.is_dir():
            return None
        videos = sorted(
            [
                f.name
                for f in target_dir.iterdir()
                if f.is_file() and f.suffix.lower() in VIDEO_EXTS
            ],
            key=natural_key,
        )
        if not (0 <= video_index < len(videos)):
            return None
        return target_dir / videos[video_index]

    return None


class RobustHTTPServer(ThreadingHTTPServer):
    request_queue_size = 256
    daemon_threads = True
    allow_reuse_address = True


class ComicHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def log_message(self, format, *args):
        pass

    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def stream_file(self, file_path: Path):
        file_size = file_path.stat().st_size
        mime = guess_mime(str(file_path))
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header and range_header.startswith("bytes="):
            spec = range_header[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                    end = int(parts[1]) if parts[1] else file_size - 1
                elif parts[1]:
                    suffix_len = int(parts[1])
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
                if start > end or start >= file_size:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{file_size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                end = min(end, file_size - 1)
                status = HTTPStatus.PARTIAL_CONTENT
            except ValueError:
                start = 0
                end = file_size - 1
                status = HTTPStatus.OK

        content_length = (end - start) + 1
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(content_length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()

        try:
            with file_path.open("rb") as f:
                f.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk = f.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            index_file = STATIC_DIR / "index.html"
            if not index_file.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "index.html missing")
                return
            data = index_file.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/comics":
            self.send_json({"comics": list_comics(), "comics_dir": str(COMICS_DIR)})
            return

        if path.startswith("/api/page/"):
            parts = path[len("/api/page/"):].split("/")
            if len(parts) != 2:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            raw_id = urllib.parse.unquote(parts[0])
            try:
                page_index = int(parts[1])
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            resolved = resolve_page(raw_id, page_index)
            if resolved is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            data, mime = resolved
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        if path.startswith("/api/video/"):
            parts = path[len("/api/video/"):].split("/")
            if len(parts) != 2:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            raw_id = urllib.parse.unquote(parts[0])
            try:
                video_index = int(parts[1])
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            video_path = resolve_video_path(raw_id, video_index)
            if video_path is None:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self.stream_file(video_path)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/upload":
            qs = urllib.parse.parse_qs(parsed.query)
            comic_name = safe_name(qs.get("comic", ["Yeni_Klasor"])[0])
            filename = safe_name(Path(qs.get("filename", ["file.bin"])[0]).name)
            ext = Path(filename).suffix.lower()

            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 2 * 1024 * 1024 * 1024:
                self.send_json({"error": "Geçersiz dosya boyutu"}, HTTPStatus.BAD_REQUEST)
                return

            COMICS_DIR.mkdir(parents=True, exist_ok=True)

            if ext in ARCHIVE_EXTS:
                target = (COMICS_DIR / filename).resolve()
                if target.parent != COMICS_DIR:
                    self.send_json({"error": "Geçersiz yol"}, HTTPStatus.BAD_REQUEST)
                    return
                self._write_stream_to_file(target, length)
                self.send_json({"ok": True, "saved": filename})
                return

            if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
                self.send_json({"error": "Desteklenmeyen dosya türü"}, HTTPStatus.BAD_REQUEST)
                return

            target_dir = (COMICS_DIR / comic_name).resolve()
            if target_dir.parent != COMICS_DIR:
                self.send_json({"error": "Geçersiz klasör"}, HTTPStatus.BAD_REQUEST)
                return
            target_dir.mkdir(parents=True, exist_ok=True)
            self._write_stream_to_file(target_dir / filename, length)
            self.send_json({"ok": True, "saved": f"{comic_name}/{filename}"})
            return

        if path == "/api/reorder":
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 2 * 1024 * 1024:
                self.send_json({"error": "Geçersiz istek"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                raw_id = str(body.get("raw_id", ""))
                order = body.get("order", [])
                if not isinstance(order, list):
                    raise ValueError("order must be list")
            except Exception:
                self.send_json({"error": "Geçersiz JSON"}, HTTPStatus.BAD_REQUEST)
                return

            if raw_id.startswith("dir:"):
                target_dir = (COMICS_DIR / raw_id[4:]).resolve()
                if target_dir.parent != COMICS_DIR or not target_dir.is_dir():
                    self.send_json({"error": "Klasör bulunamadı"}, HTTPStatus.NOT_FOUND)
                    return
                (target_dir / "order.json").write_text(
                    json.dumps([str(x) for x in order], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.send_json({"ok": True})
                return

            if raw_id == "root:all":
                (COMICS_DIR / "order.json").write_text(
                    json.dumps([str(x) for x in order], ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                self.send_json({"ok": True})
                return

            self.send_json({"error": "Arşiv dosyaları yeniden sıralanamaz"}, HTTPStatus.BAD_REQUEST)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def _write_stream_to_file(self, target: Path, length: int):
        remaining = length
        with target.open("wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(CHUNK_SIZE, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)


if __name__ == "__main__":
    import threading

    COMICS_DIR.mkdir(parents=True, exist_ok=True)
    ports = [PORT]
    extra_ports = os.environ.get("EXTRA_PORTS", "")
    for p in extra_ports.split(","):
        p = p.strip()
        if p.isdigit() and int(p) not in ports:
            ports.append(int(p))

    servers = []
    for p in ports:
        try:
            srv = RobustHTTPServer(("0.0.0.0", p), ComicHandler)
            servers.append((p, srv))
            print(f"Comic & Video Reader listening on http://0.0.0.0:{p} (dir: {COMICS_DIR})", flush=True)
        except OSError as e:
            print(f"Warning: could not bind port {p}: {e}", flush=True)

    if not servers:
        raise SystemExit("No ports could be bound.")

    for p, srv in servers[1:]:
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

    servers[0][1].serve_forever()
