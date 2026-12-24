#!/usr/bin/env python3
"""Local web interface and JSON API for ZipFolderRepair."""
from __future__ import annotations

import json
import mimetypes
import os
import shutil
import sys
import threading
import traceback
import uuid
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import extract_zip_gui as core

WEB_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent)) / "web"
_PREPARED: dict[str, tuple[list[core.ExtractionJob], Path]] = {}
_PREPARED_LOCK = threading.Lock()
_HTTP_SERVER: ThreadingHTTPServer | None = None


def _history_record(record: dict) -> dict:
    """Drop absolute profile paths from browser-visible history records."""
    public = dict(record)
    for key in ("archive_path", "mod_folder", "manifest_path"):
        value = public.get(key)
        if isinstance(value, str) and value:
            public[key] = value.replace("\\", "/").rsplit("/", 1)[-1]
    return public


def _latest_by_mod(records: list[dict]) -> list[dict]:
    latest: dict[str, dict] = {}
    for record in records:
        key = (
            record.get("steam_item_id")
            or record.get("manifest_mod_id")
            or record.get("name")
            or record.get("record_id")
        )
        latest[str(key)] = record
    return sorted(
        latest.values(),
        key=lambda row: row.get("last_downloaded_at") or "",
        reverse=True,
    )


def _load_state() -> dict:
    config = core.load_app_config()
    try:
        history = [_history_record(record) for record in core.read_mod_log()]
    except OSError:
        history = []
    root_text = config.get("local_mods_root") or config.get("mods_root") or ""
    local_rows: list[dict] = []
    scan_error = None
    if root_text and Path(root_text).is_dir():
        try:
            local_rows = core.scan_local_mod_directories(Path(root_text))
        except OSError as exc:
            scan_error = str(exc)
    return {
        "config": config,
        "dashboard": _latest_by_mod(history),
        "history": history,
        "local_mods": local_rows,
        "local_mods_error": scan_error,
        "log_path": "~/.zip_folder_repair/mods_log.jsonl",
    }


def _safe_path(value: object, label: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Hãy nhập đường dẫn {label}.")
    return Path(value.strip().strip('"')).expanduser()


def _prepare(payload: dict) -> dict:
    archives_raw = payload.get("archives")
    if not isinstance(archives_raw, list) or not archives_raw:
        raise ValueError("Hãy thêm ít nhất một đường dẫn ZIP.")
    archives: list[Path] = []
    for item in archives_raw:
        path = _safe_path(item, "ZIP")
        if path.suffix.casefold() != ".zip" or not path.is_file():
            raise ValueError(f"Không tìm thấy file ZIP hợp lệ: {path}")
        archives.append(path)

    output_root = _safe_path(payload.get("output_root"), "thư mục Mods")
    if not output_root.is_dir():
        raise ValueError(f"Thư mục Mods không tồn tại hoặc không truy cập được: {output_root}")

    mode = payload.get("mode", "smart")
    if mode not in {"smart", "steam", "manifest", "archive"}:
        raise ValueError("Chế độ đặt tên không hợp lệ.")
    rename_archives = bool(payload.get("rename_archives")) and mode in {
        "smart", "steam", "manifest"
    }
    if mode == "steam":
        invalid = [path.name for path in archives if not path.stem.isdigit()]
        if invalid:
            raise ValueError(
                "Chế độ Steam yêu cầu ZIP có tên là Workshop ID dạng số; "
                f"file không phù hợp: {invalid[0]}"
            )

    jobs = core.prepare_extraction_jobs(
        archives,
        output_root,
        mode == "steam",
        rename_archives=rename_archives,
        use_manifest_name=mode == "manifest",
        use_smart_name=mode == "smart",
    )
    batch_id = uuid.uuid4().hex
    with _PREPARED_LOCK:
        _PREPARED[batch_id] = (jobs, output_root)
    return {
        "batch_id": batch_id,
        "jobs": [
            {
                "index": index,
                "archive": job.archive.name,
                "destination": str(job.destination),
                "conflict": job.destination.exists(),
                "rename_to": str(job.archive_rename_to) if job.archive_rename_to else None,
            }
            for index, job in enumerate(jobs)
        ],
    }


def _run_batch(payload: dict) -> dict:
    batch_id = payload.get("batch_id")
    with _PREPARED_LOCK:
        prepared = _PREPARED.pop(batch_id, None)
    if prepared is None:
        raise ValueError("Batch đã hết hạn hoặc không tồn tại. Hãy chuẩn bị lại.")
    jobs, output_root = prepared
    actions = payload.get("actions") or {}
    resolved: list[core.ExtractionJob] = []
    reserved: set[str] = set()

    def normalized(path: Path) -> str:
        return os.path.normcase(str(path.resolve())).casefold()

    for index, job in enumerate(jobs):
        destination = job.destination
        key = normalized(destination)
        action = actions.get(str(index), "")
        if destination.exists() or key in reserved:
            if action == "cancel":
                return {"cancelled": True, "message": "Đã hủy toàn bộ batch theo yêu cầu."}
            if action == "skip":
                continue
            if action == "copy":
                suffix = 1
                while True:
                    label = " (copy)" if suffix == 1 else f" (copy {suffix})"
                    candidate = destination.with_name(destination.name + label)
                    candidate_key = normalized(candidate)
                    if not candidate.exists() and candidate_key not in reserved:
                        destination = candidate
                        key = candidate_key
                        break
                    suffix += 1
            elif action == "replace":
                if destination.is_symlink():
                    raise ValueError(f"Từ chối thay thế symlink không an toàn: {destination}")
                job.replace_existing = True
            else:
                raise ValueError(f"Chưa chọn cách xử lý folder trùng: {destination.name}")
        job.destination = destination
        reserved.add(key)
        resolved.append(job)

    completed: list[dict] = []
    warnings: list[str] = []
    total_files = 0
    total_bytes = 0
    for job in resolved:
        incoming_manifest = core.manifest_from_archive(job.archive)
        old_manifest = core.find_existing_mod_manifest(
            job.destination.parent, job.destination, incoming_manifest
        )
        if job.replace_existing and job.destination.exists():
            if job.destination.is_symlink():
                raise ValueError(f"Từ chối xóa symlink không an toàn: {job.destination}")
            if job.destination.is_dir():
                shutil.rmtree(job.destination)
            else:
                job.destination.unlink()
        files, byte_count = core.extract_zip_recovering_folders(job.archive, job.destination)
        total_files += files
        total_bytes += byte_count
        manifest = core.parse_manifest(job.destination)
        old_version = (
            old_manifest.get("current_version")
            if old_manifest is not None
            else manifest.get("current_version")
        )
        record = core.make_mod_log_record(job, manifest, old_version)
        try:
            core.append_mod_log(record)
        except OSError as exc:
            warnings.append(f"Đã giải nén {job.archive.name} nhưng không ghi được log: {exc}")

        renamed = None
        if job.archive_rename_to:
            try:
                old_path = job.archive
                core.rename_file_without_overwrite(old_path, job.archive_rename_to)
                renamed = {"old_path": str(old_path), "new_path": str(job.archive_rename_to)}
            except OSError as exc:
                warnings.append(f"Đã giải nén nhưng không đổi được tên ZIP {job.archive.name}: {exc}")
        completed.append({
            "archive": job.archive.name,
            "destination": str(job.destination),
            "files": files,
            "bytes": byte_count,
            "rename": renamed,
        })

    return {
        "cancelled": False,
        "completed": completed,
        "skipped": len(jobs) - len(resolved),
        "total_files": total_files,
        "total_bytes": total_bytes,
        "warnings": warnings,
    }


class WebHandler(BaseHTTPRequestHandler):
    server_version = "ZipFolderRepairWeb/1.0"

    def log_message(self, fmt: str, *args) -> None:
        if sys.stdout is not None:
            print("[web] " + fmt % args)

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, value: dict) -> None:
        self._send(
            status,
            json.dumps(value, ensure_ascii=False, default=str).encode("utf-8"),
            "application/json; charset=utf-8",
        )

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length > 2_000_000:
            raise ValueError("Yêu cầu quá lớn.")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Dữ liệu JSON không hợp lệ.") from exc
        if not isinstance(value, dict):
            raise ValueError("Dữ liệu gửi lên phải là một đối tượng JSON.")
        return value

    def _origin_is_local(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        origin_url = urlparse(origin)
        origin_host = origin_url.netloc.casefold()
        request_host = self.headers.get("Host", "").casefold()
        if origin_host and origin_host == request_host:
            return True
        # Arena proxies the sandbox preview under this controlled origin and
        # may rewrite the upstream Host header while preserving Origin.
        return bool(origin_url.hostname and origin_url.hostname.endswith(".e2b.app"))

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            self._json(200, _load_state())
            return
        if parsed.path == "/":
            file_path = WEB_ROOT / "index.html"
        elif parsed.path.startswith("/web/"):
            relative = Path(unquote(parsed.path[len("/web/"):]))
            if relative.is_absolute() or ".." in relative.parts:
                self._json(404, {"error": "Not found"})
                return
            file_path = WEB_ROOT / relative
        else:
            self._json(404, {"error": "Not found"})
            return
        try:
            content = file_path.read_bytes()
        except OSError:
            self._json(404, {"error": "Not found"})
            return
        mime = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        if mime.startswith("text/") or mime in {"application/javascript", "application/json"}:
            mime += "; charset=utf-8"
        self._send(200, content, mime)

    def do_POST(self) -> None:
        if not self._origin_is_local():
            self._json(403, {"error": "Cross-origin request rejected."})
            return
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
            if parsed.path == "/api/prepare":
                self._json(200, _prepare(payload))
            elif parsed.path == "/api/extract":
                result = _run_batch(payload)
                self._json(200, result)
            elif parsed.path == "/api/scan":
                root = _safe_path(payload.get("mods_root"), "thư mục Mods")
                rows = core.scan_local_mod_directories(root)
                self._json(200, {"root": str(root), "rows": rows})
            elif parsed.path == "/api/config":
                config = core.load_app_config()
                for key in ("mods_root", "local_mods_root", "folder_name_mode", "rename_zip", "archives"):
                    if key in payload:
                        config[key] = payload[key]
                core.save_app_config(config)
                self._json(200, {"saved": True})
            elif parsed.path == "/api/shutdown":
                self._json(200, {"stopping": True})
                if _HTTP_SERVER is not None:
                    threading.Thread(target=_HTTP_SERVER.shutdown, daemon=True).start()
            else:
                self._json(404, {"error": "Not found"})
        except (ValueError, OSError, RuntimeError, core.zipfile.BadZipFile) as exc:
            self._json(400, {"error": str(exc)})
        except Exception as exc:
            if sys.stderr is not None:
                traceback.print_exc(file=sys.stderr)
            self._json(500, {"error": str(exc) or "Internal server error"})


def run_server() -> None:
    global _HTTP_SERVER
    host = os.environ.get("ZIPFOLDER_HOST", "127.0.0.1")
    port = int(os.environ.get("ZIPFOLDER_PORT", "8765"))
    server = ThreadingHTTPServer((host, port), WebHandler)
    _HTTP_SERVER = server
    address = f"http://127.0.0.1:{port}/"
    if sys.stdout is not None:
        print(f"ZipFolderRepair web is running at {address}")
    if os.environ.get("ZIPFOLDER_OPEN_BROWSER", "1") != "0":
        threading.Timer(0.7, lambda: webbrowser.open(address)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
