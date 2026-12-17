#!/usr/bin/env python3
"""Tkinter GUI to safely extract ZIPs with zero-byte folder entries mislabelled as files.

Run with: python extract_zip_gui.py
Requires only Python's standard library (including Tkinter).
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import stat
import sys
import threading
import traceback
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
try:
    import tkinter as tk
    from tkinter import BOTH, END, LEFT, X, filedialog, messagebox, ttk
except ImportError:  # Tkinter is optional on some Linux Python distributions.
    tk = None
    BOTH = LEFT = X = None
    filedialog = messagebox = ttk = None


@dataclass
class ZipMember:
    info: zipfile.ZipInfo
    parts: tuple[str, ...]
    is_directory: bool


@dataclass
class ExtractionJob:
    archive: Path
    destination: Path
    mod_title: str | None = None
    steam_metadata: dict = field(default_factory=dict)
    replace_existing: bool = False
    archive_rename_to: Path | None = None


def fetch_steam_workshop_details(workshop_id: str) -> dict:
    """Fetch public Workshop title and last-published timestamp."""
    if not re.fullmatch(r"\d+", workshop_id):
        raise ValueError("Steam Workshop ID phải chỉ gồm chữ số.")

    endpoint = "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1/"
    body = urllib.parse.urlencode(
        {"itemcount": "1", "publishedfileids[0]": workshop_id}
    ).encode("ascii")
    request = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "ZipFolderRepair/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(
            f"Không thể lấy metadata Steam cho Workshop ID {workshop_id}."
        ) from exc

    details = payload.get("response", {}).get("publishedfiledetails", [])
    if not details or int(details[0].get("result", 0)) != 1:
        raise RuntimeError(
            f"Steam không trả về mod hợp lệ cho Workshop ID {workshop_id}. "
            "Có thể mod không tồn tại hoặc không công khai."
        )
    detail = details[0]
    title = str(detail.get("title", "")).strip()
    if not title:
        raise RuntimeError(f"Steam không trả về tên cho Workshop ID {workshop_id}.")
    try:
        updated_timestamp = int(detail.get("time_updated", 0)) or None
    except (TypeError, ValueError):
        updated_timestamp = None
    updated_utc = (
        datetime.fromtimestamp(updated_timestamp, timezone.utc).isoformat(timespec="seconds")
        if updated_timestamp
        else None
    )
    updated_local = (
        datetime.fromtimestamp(updated_timestamp, timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds")
        if updated_timestamp
        else None
    )
    return {
        "title": title,
        "time_updated": updated_timestamp,
        "updated_at_utc": updated_utc,
        "updated_at_local": updated_local,
    }


def safe_folder_name(title: str, fallback: str) -> str:
    """Make a Workshop title safe and portable as a Windows folder name."""
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", title)
    title = re.sub(r"\s+", " ", title).strip().rstrip(". ")
    title = title[:120].rstrip(". ")
    if not title or title in {".", ".."}:
        title = fallback
    reserved = {"CON", "PRN", "AUX", "NUL"}
    reserved.update(f"COM{i}" for i in range(1, 10))
    reserved.update(f"LPT{i}" for i in range(1, 10))
    if title.split(".", 1)[0].upper() in reserved:
        title = f"_{title}"
    return title


def safe_workshop_name(title: str, workshop_id: str) -> str:
    """Keep the numeric Workshop ID in a portable title, even if it is long."""
    suffix = f" ({workshop_id})"
    max_title_length = max(1, 120 - len(suffix))
    safe_title = safe_folder_name(title, workshop_id)[:max_title_length].rstrip(". ")
    return safe_folder_name(f"{safe_title}{suffix}", workshop_id)


def rename_file_without_overwrite(source: Path, target: Path) -> None:
    """Rename a file without ever replacing an existing path."""
    if os.path.lexists(target):
        raise FileExistsError(target)
    if os.name == "nt":
        # Windows os.rename already refuses to replace an existing destination.
        source.rename(target)
        return

    # On POSIX, Path.rename replaces an existing destination. A hard link is
    # created atomically without replacement, then the original name is removed.
    os.link(source, target)
    try:
        source.unlink()
    except OSError:
        try:
            target.unlink()
        except OSError:
            pass
        raise


def manifest_from_archive(archive_path: Path) -> dict:
    """Read identity and version fields from a ZIP's matching manifest.xml."""
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            candidates = [
                info for info in archive.infolist()
                if not info.is_dir()
                and PurePosixPath(info.filename.replace("\\", "/")).name.casefold()
                == "manifest.xml"
            ]
            if not candidates:
                return {"manifest_error": "manifest.xml not found in ZIP"}
            candidates.sort(
                key=lambda info: (
                    "/" in info.filename.replace("\\", "/"),
                    info.filename.casefold(),
                )
            )
            member = candidates[0]
            root = ET.fromstring(archive.read(member))
            values = {
                element.tag.rsplit("}", 1)[-1].casefold(): (element.text or "").strip()
                for element in root.iter()
                if (element.text or "").strip()
            }
            return {
                "manifest_path": member.filename,
                "manifest_id": values.get("id"),
                "name": values.get("name"),
                "author": values.get("author"),
                "current_version": values.get("modversion"),
                "manifest_error": None,
            }
    except (OSError, zipfile.BadZipFile, ET.ParseError, RuntimeError) as exc:
        return {"manifest_error": f"Could not read manifest.xml from ZIP: {exc}"}


def manifest_name_from_archive(archive_path: Path) -> tuple[str | None, str | None]:
    """Read the mod Name from the manifest.xml inside a ZIP, if available."""
    manifest = manifest_from_archive(archive_path)
    return manifest.get("name"), manifest.get("manifest_error")


def prepare_extraction_jobs(
    archive_paths: list[Path],
    output_root: Path,
    use_steam_title: bool,
    progress=None,
    rename_archives: bool = False,
    use_manifest_name: bool = False,
) -> list[ExtractionJob]:
    """Build one non-colliding output folder per archive."""
    metadata_cache: dict[str, dict] = {}
    used_names: set[str] = set()
    jobs: list[ExtractionJob] = []
    reserved_archive_paths = {
        os.path.normcase(str(path.resolve())).casefold() for path in archive_paths
    }
    if use_steam_title and use_manifest_name:
        raise ValueError("Chỉ có thể chọn một nguồn tên folder.")
    if rename_archives and (not use_steam_title or use_manifest_name):
        raise ValueError("Chỉ có thể đổi tên ZIP gốc khi dùng tên Steam Workshop.")

    for index, archive in enumerate(archive_paths, start=1):
        workshop_id = archive.stem if re.fullmatch(r"\d+", archive.stem) else None
        if (use_steam_title or rename_archives) and workshop_id is None:
            action = "đổi tên file ZIP" if rename_archives else "đặt tên folder theo Steam"
            raise ValueError(
                f"Không thể {action}: tên ZIP '{archive.name}' không phải Workshop ID dạng số."
            )

        metadata: dict = {}
        if workshop_id:
            if progress:
                progress(index, len(archive_paths), archive.name)
            if workshop_id not in metadata_cache:
                try:
                    metadata_cache[workshop_id] = fetch_steam_workshop_details(workshop_id)
                except Exception as exc:
                    metadata_cache[workshop_id] = {"lookup_error": str(exc)}
            metadata = metadata_cache[workshop_id]

        title = metadata.get("title")
        resolved_name = title
        if use_steam_title:
            if not title:
                raise RuntimeError(
                    metadata.get("lookup_error")
                    or f"Không có tên Steam cho Workshop ID {workshop_id}."
                )
            base_name = safe_workshop_name(title, workshop_id or archive.stem)
        elif use_manifest_name:
            manifest_name, _manifest_error = manifest_name_from_archive(archive)
            if manifest_name:
                resolved_name = manifest_name
                base_name = safe_folder_name(manifest_name, archive.stem)
            else:
                # Manifest naming is the default, but an absent/broken Name
                # should not block extraction: fall back to the ZIP stem.
                resolved_name = archive.stem
                base_name = safe_folder_name(archive.stem, archive.stem)
        else:
            base_name = safe_folder_name(archive.stem, archive.stem)

        candidate = base_name
        suffix = 2
        while candidate.casefold() in used_names:
            candidate = f"{base_name} ({suffix})"
            suffix += 1
        used_names.add(candidate.casefold())

        archive_rename_to = None
        if rename_archives:
            if not title:
                raise RuntimeError(
                    metadata.get("lookup_error")
                    or f"Không có tên Steam để đổi tên ZIP {archive.name}."
                )
            renamed_stem = safe_workshop_name(title, workshop_id or archive.stem)
            archive_rename_to = archive.with_name(f"{renamed_stem}.zip")
            rename_key = os.path.normcase(str(archive_rename_to.resolve())).casefold()
            current_key = os.path.normcase(str(archive.resolve())).casefold()
            if rename_key == current_key:
                archive_rename_to = None
            else:
                suffix = 2
                while rename_key in reserved_archive_paths or archive_rename_to.exists():
                    archive_rename_to = archive.with_name(f"{renamed_stem} ({suffix}).zip")
                    rename_key = os.path.normcase(str(archive_rename_to.resolve())).casefold()
                    suffix += 1
                reserved_archive_paths.add(rename_key)

        jobs.append(
            ExtractionJob(
                archive, output_root / candidate, resolved_name, metadata,
                archive_rename_to=archive_rename_to,
            )
        )

    return jobs


def _safe_parts(member_name: str) -> tuple[str, ...]:
    """Return validated ZIP path components; reject absolute and traversal paths."""
    normalized = member_name.replace("\\", "/")
    if not normalized or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError(f"Đường dẫn không an toàn trong ZIP: {member_name!r}")

    # A single trailing slash is normal for directory entries. Empty components
    # elsewhere, dot segments, and parent segments are rejected rather than fixed.
    trimmed = normalized[:-1] if normalized.endswith("/") else normalized
    parts = trimmed.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Đường dẫn không an toàn trong ZIP: {member_name!r}")
    return tuple(parts)


def _inspect_archive(archive: zipfile.ZipFile) -> tuple[list[ZipMember], set[tuple[str, ...]]]:
    """Validate members and infer folders from paths such as ``Art/file.png``.

    Some ZIP creators store a zero-byte entry named ``Art`` as a regular file,
    even though other entries are located under ``Art/...``. Such entries are
    treated as folder markers. A non-empty file colliding with an inferred
    folder is rejected to avoid discarding data.
    """
    members: list[ZipMember] = []
    directories: set[tuple[str, ...]] = set()
    seen_files: set[tuple[str, ...]] = set()

    for info in archive.infolist():
        parts = _safe_parts(info.filename)
        mode = (info.external_attr >> 16) & 0xFFFF
        kind = stat.S_IFMT(mode)
        if kind == stat.S_IFLNK:
            raise ValueError(f"ZIP có liên kết tượng trưng không được hỗ trợ: {info.filename}")

        is_directory = info.is_dir() or info.filename.endswith("/") or kind == stat.S_IFDIR
        if is_directory:
            directories.add(parts)
            members.append(ZipMember(info, parts, True))
        else:
            if parts in seen_files:
                raise ValueError(f"ZIP có tên file bị lặp: {'/'.join(parts)}")
            seen_files.add(parts)
            members.append(ZipMember(info, parts, False))
            for index in range(1, len(parts)):
                directories.add(parts[:index])

    for member in members:
        if not member.is_directory and member.parts in directories:
            if member.info.file_size != 0:
                raise ValueError(
                    "ZIP có xung đột: mục không rỗng đồng thời là file và thư mục "
                    f"({'/'.join(member.parts)}). Không thể tự giải nén an toàn."
                )

    return members, directories


def extract_zip_recovering_folders(
    archive_path: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    progress=None,
) -> tuple[int, int]:
    """Extract a ZIP, inferring directories from descendant member paths.

    Returns (number_of_files_written, total_uncompressed_bytes).
    """
    archive_path = Path(archive_path)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()

    with zipfile.ZipFile(archive_path, "r") as archive:
        members, directories = _inspect_archive(archive)

        # Verify CRCs before writing anything to the destination.
        bad_member = archive.testzip()
        if bad_member is not None:
            raise zipfile.BadZipFile(f"Kiểm tra CRC thất bại tại: {bad_member}")

        def make_directory(parts: tuple[str, ...]) -> None:
            path = destination.joinpath(*parts)
            resolved = path.resolve()
            if os.path.commonpath((str(root), str(resolved))) != str(root):
                raise ValueError(f"Đường dẫn thoát khỏi thư mục đích: {'/'.join(parts)}")
            # Do not follow an existing symlink in the destination tree.
            current = destination
            for component in parts:
                current = current / component
                if current.is_symlink():
                    raise ValueError(f"Thư mục đích có symlink không an toàn: {current}")
            path.mkdir(parents=True, exist_ok=True)

        for directory in sorted(directories, key=lambda item: (len(item), item)):
            make_directory(directory)

        files = [
            member for member in members
            if not member.is_directory and member.parts not in directories
        ]
        total_bytes = sum(member.info.file_size for member in files)
        written = 0
        bytes_written = 0

        for member in files:
            output_path = destination.joinpath(*member.parts)
            make_directory(member.parts[:-1])
            resolved = output_path.resolve()
            if os.path.commonpath((str(root), str(resolved))) != str(root):
                raise ValueError(f"Đường dẫn thoát khỏi thư mục đích: {'/'.join(member.parts)}")
            if output_path.is_symlink():
                raise ValueError(f"File đích là symlink, đã từ chối ghi: {output_path}")

            with archive.open(member.info, "r") as source, output_path.open("wb") as target:
                shutil.copyfileobj(source, target)
            written += 1
            bytes_written += member.info.file_size
            if progress:
                progress(written, len(files), bytes_written, total_bytes)

    return written, total_bytes


def find_manifest(mod_folder: Path) -> Path | None:
    direct = mod_folder / "manifest.xml"
    if direct.is_file():
        return direct
    matches = sorted(mod_folder.rglob("manifest.xml"))
    return matches[0] if matches else None


def parse_manifest(mod_folder: Path) -> dict:
    """Read the common ModVersion manifest fields from an extracted mod."""
    manifest_path = find_manifest(mod_folder)
    if manifest_path is None:
        return {"manifest_error": "manifest.xml not found"}
    try:
        root = ET.parse(manifest_path).getroot()
        values = {
            element.tag.rsplit("}", 1)[-1].lower(): (element.text or "").strip()
            for element in root.iter()
            if (element.text or "").strip()
        }
        return {
            "manifest_path": str(manifest_path),
            "manifest_id": values.get("id"),
            "name": values.get("name"),
            "author": values.get("author"),
            "current_version": values.get("modversion"),
            "manifest_error": None,
        }
    except (ET.ParseError, OSError) as exc:
        return {
            "manifest_path": str(manifest_path),
            "manifest_error": f"Could not parse manifest.xml: {exc}",
        }


def find_existing_mod_manifest(
    mods_root: Path, destination: Path, incoming_manifest: dict
) -> dict | None:
    """Find the installed copy matching a new ZIP by manifest ID, name, or folder."""
    if not mods_root.is_dir():
        return None

    incoming_id = (incoming_manifest.get("manifest_id") or "").strip().casefold()
    incoming_name = (incoming_manifest.get("name") or "").strip().casefold()
    destination_key = os.path.normcase(str(destination.resolve())).casefold()
    candidates = sorted(
        (path for path in mods_root.iterdir() if path.is_dir() and not path.is_symlink()),
        key=lambda path: (path.name.casefold(), path.name),
    )
    matches: list[tuple[bool, dict]] = []
    for folder in candidates:
        existing = parse_manifest(folder)
        existing_id = (existing.get("manifest_id") or "").strip().casefold()
        existing_name = (existing.get("name") or "").strip().casefold()
        is_destination = (
            os.path.normcase(str(folder.resolve())).casefold() == destination_key
        )

        if incoming_id and existing_id:
            if incoming_id != existing_id:
                continue
            matches.append((is_destination, existing))
            continue

        # If either manifest lacks an ID, use its name or the intended folder
        # as a fallback, but don't match a known different manifest name.
        if incoming_name and existing_name:
            if incoming_name != existing_name:
                continue
            matches.append((is_destination, existing))
        elif is_destination:
            matches.append((True, existing))

    if not matches:
        return None
    matches.sort(key=lambda item: not item[0])
    return matches[0][1]


def scan_local_mod_directories(mods_root: Path) -> list[dict]:
    """Scan direct mod folders and prefer manifest Name over the folder name."""
    if not mods_root.is_dir():
        raise FileNotFoundError(f"Mods directory does not exist: {mods_root}")
    results: list[dict] = []
    folders = sorted(
        (path for path in mods_root.iterdir() if path.is_dir() and not path.is_symlink()),
        key=lambda path: path.name.casefold(),
    )
    for folder in folders:
        manifest = parse_manifest(folder)
        manifest_name = (manifest.get("name") or "").strip()
        display_name = manifest_name or folder.name
        conflict = bool(manifest_name and manifest_name.casefold() != folder.name.casefold())
        error = manifest.get("manifest_error")
        if error == "manifest.xml not found":
            status = "Không có manifest.xml"
        elif error:
            status = "Lỗi đọc manifest.xml"
        elif conflict:
            status = "OK — tên manifest được ưu tiên"
        elif not manifest_name:
            status = "OK — dùng tên folder"
        else:
            status = "OK"
        results.append({
            "mod_name": display_name,
            "folder_name": folder.name,
            "manifest_id": manifest.get("manifest_id"),
            "author": manifest.get("author"),
            "mod_version": manifest.get("current_version"),
            "manifest_status": status,
            "has_manifest": bool(manifest.get("manifest_path")),
            "folder_path": str(folder),
        })
    return results


def sortable_column_key(value: str, column: str):
    """Natural, case-insensitive key used by clickable Treeview headers."""
    text = str(value or "").strip()
    if column in {"current_version", "old_version", "mod_version"}:
        pieces = re.findall(r"\d+|[A-Za-z]+", text)
        if any(piece.isdigit() for piece in pieces):
            return (0, tuple((0, int(piece)) if piece.isdigit() else (1, piece.casefold()) for piece in pieces))
    if column in {"steam_item_id", "manifest_id"} and text.isdigit():
        return (0, int(text))
    return (1, text.casefold())


def compare_mod_versions(current: str | None, old: str | None) -> str:
    """Compare the downloaded version with the previously installed version."""
    if not current or not old or current.casefold() == "unknown" or old.casefold() == "unknown":
        return "Unknown"
    if current.strip().casefold() == old.strip().casefold():
        return "Unchanged"

    current_parts = [int(part) for part in re.findall(r"\d+", current)]
    old_parts = [int(part) for part in re.findall(r"\d+", old)]
    if not current_parts or not old_parts:
        return "Unknown"
    width = max(len(current_parts), len(old_parts))
    current_parts.extend([0] * (width - len(current_parts)))
    old_parts.extend([0] * (width - len(old_parts)))
    if current_parts > old_parts:
        return "Updated"
    if current_parts < old_parts:
        return "Downgraded"
    return "Unchanged"


def make_mod_log_record(
    job: ExtractionJob, manifest: dict, old_version: str | None
) -> dict:
    downloaded_at = datetime.now().astimezone().isoformat(timespec="seconds")
    workshop_id = job.archive.stem if re.fullmatch(r"\d+", job.archive.stem) else None
    current_version = manifest.get("current_version")
    return {
        "record_id": uuid.uuid4().hex,
        "name": manifest.get("name") or job.mod_title or job.archive.stem,
        "author": manifest.get("author"),
        "steam_item_id": workshop_id,
        "steam_url": (
            f"https://steamcommunity.com/sharedfiles/filedetails/?id={workshop_id}"
            if workshop_id
            else None
        ),
        "manifest_mod_id": manifest.get("manifest_id"),
        "last_downloaded_at": downloaded_at,
        "current_version": current_version,
        "old_version": old_version,
        "version_status": compare_mod_versions(current_version, old_version),
        "steam_title": job.steam_metadata.get("title"),
        "steam_updated_at": job.steam_metadata.get("updated_at_local"),
        "steam_updated_at_utc": job.steam_metadata.get("updated_at_utc"),
        "steam_updated_timestamp": job.steam_metadata.get("time_updated"),
        "steam_lookup_error": job.steam_metadata.get("lookup_error"),
        "archive_path": str(job.archive),
        "mod_folder": str(job.destination),
        "manifest_path": manifest.get("manifest_path"),
        "manifest_error": manifest.get("manifest_error"),
    }


def get_log_path() -> Path:
    """Store the persistent log outside the selected Mods output folders."""
    return Path.home() / ".zip_folder_repair" / "mods_log.jsonl"


def append_mod_log(record: dict, log_path: Path | None = None) -> Path:
    path = log_path or get_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    return path


def read_mod_log(log_path: Path | None = None) -> list[dict]:
    path = log_path or get_log_path()
    if not path.is_file():
        return []
    records: list[dict] = []
    with path.open("r", encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
                if isinstance(record, dict):
                    records.append(record)
            except json.JSONDecodeError:
                continue
    return records


def format_local_datetime(value) -> str:
    """Render an ISO timestamp as local time in Steam-like DD/MM @ hh:mm am/pm format."""
    if value is None or value == "":
        return "Unknown"
    try:
        if isinstance(value, (int, float)):
            parsed = datetime.fromtimestamp(value, timezone.utc)
        else:
            text = str(value).strip()
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        local = parsed.astimezone()
        hour = local.strftime("%I").lstrip("0") or "12"
        meridiem = "am" if local.hour < 12 else "pm"
        return f"{local.strftime('%d/%m')} @ {hour}:{local.strftime('%M')} {meridiem}"
    except (TypeError, ValueError, OverflowError, OSError):
        return str(value)


class ZipExtractorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("ZIP extractor — khôi phục folder 0 byte")
        self.root.minsize(900, 640)
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.archive_paths: list[Path] = []
        self.log_path = get_log_path()
        self._dashboard_signature = None
        self._tree_sort_state: dict[object, tuple[str, bool]] = {}
        self._tree_heading_texts: dict[object, dict[str, str]] = {}
        self.current_mods_root: Path | None = None

        self.mods_root_var = tk.StringVar()
        self.local_mod_status_var = tk.StringVar(value="Chọn thư mục Mods rồi nhấn Quét.")
        for record in reversed(read_mod_log(self.log_path)):
            mod_folder = record.get("mod_folder")
            if mod_folder:
                candidate_root = Path(mod_folder).parent
                if candidate_root.is_dir():
                    self.current_mods_root = candidate_root
                    self.mods_root_var.set(str(candidate_root))
                    break
        self.destination_var = tk.StringVar()
        self.folder_name_mode_var = tk.StringVar(value="manifest")
        self.rename_zip_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Chọn file ZIP để bắt đầu.")
        self.progress_var = tk.DoubleVar(value=0)

        self._build_ui()
        self.root.after(120, self._poll_events)
        self.root.after(1500, self._schedule_dashboard_refresh)

    def _build_ui(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=BOTH, expand=True)
        extract_tab = ttk.Frame(self.notebook, padding=18)
        dashboard_tab = ttk.Frame(self.notebook, padding=12)
        local_mods_tab = ttk.Frame(self.notebook, padding=12)
        self.notebook.add(extract_tab, text="Giải nén ZIP")
        self.notebook.add(dashboard_tab, text="Dashboard / Log")
        self.notebook.add(local_mods_tab, text="Mods cục bộ")
        outer = extract_tab

        ttk.Label(
            outer,
            text="Giải nén ZIP lỗi — hỗ trợ chọn nhiều mod",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            outer,
            text=(
                "Có thể chọn nhiều ZIP cùng lúc. Mỗi ZIP được giải nén vào folder riêng; "
                "folder lỗi 0 byte được khôi phục. Nếu folder đích đã tồn tại, bạn có thể "
                "thay thế, bỏ qua ZIP hoặc tạo bản sao."
            ),
            wraplength=700,
        ).pack(anchor="w", pady=(0, 12))

        zip_frame = ttk.LabelFrame(outer, text="Các file ZIP")
        zip_frame.pack(fill=X, pady=(0, 8))
        list_frame = ttk.Frame(zip_frame)
        list_frame.pack(fill=X, padx=8, pady=(8, 4))
        self.archive_listbox = tk.Listbox(
            list_frame, height=7, selectmode=tk.EXTENDED, exportselection=False
        )
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.archive_listbox.yview)
        self.archive_listbox.configure(yscrollcommand=scrollbar.set)
        self.archive_listbox.pack(side=LEFT, fill=X, expand=True)
        scrollbar.pack(side="right", fill="y")

        zip_buttons = ttk.Frame(zip_frame)
        zip_buttons.pack(fill=X, padx=8, pady=(2, 8))
        ttk.Button(zip_buttons, text="Chọn ZIP…", command=self._browse_archives).pack(side=LEFT)
        ttk.Button(zip_buttons, text="Bỏ mục chọn", command=self._remove_selected_archives).pack(
            side=LEFT, padx=(8, 0)
        )
        ttk.Button(zip_buttons, text="Xóa danh sách", command=self._clear_archives).pack(
            side=LEFT, padx=(8, 0)
        )

        self._path_row(
            outer, "Thư mục mẹ Mods", self.destination_var, self._browse_destination
        )
        name_options = ttk.LabelFrame(outer, text="Tên folder mod")
        name_options.pack(fill=X, pady=(8, 0))
        ttk.Radiobutton(
            name_options,
            text="Tên manifest (mặc định; nếu thiếu Name sẽ dùng tên ZIP)",
            variable=self.folder_name_mode_var,
            value="manifest",
            command=self._update_rename_zip_state,
        ).pack(anchor="w", padx=8, pady=(6, 0))
        ttk.Radiobutton(
            name_options,
            text="Tên Steam Workshop (tiêu đề kèm ID số từ tên ZIP)",
            variable=self.folder_name_mode_var,
            value="steam",
            command=self._update_rename_zip_state,
        ).pack(anchor="w", padx=8)
        ttk.Radiobutton(
            name_options,
            text="Tên file ZIP (không thêm _extracted)",
            variable=self.folder_name_mode_var,
            value="archive",
            command=self._update_rename_zip_state,
        ).pack(anchor="w", padx=8)
        self.rename_zip_checkbutton = ttk.Checkbutton(
            name_options,
            text="Đồng thời đổi tên file .zip gốc theo tên Steam Workshop",
            variable=self.rename_zip_var,
            command=self._update_rename_zip_state,
        )
        self.rename_zip_checkbutton.pack(anchor="w", padx=8, pady=(2, 4))
        ttk.Label(
            outer,
            text=(
                "Mặc định lấy Name trong manifest.xml; nếu không đọc được Name, dùng tên file ZIP "
                "không kèm _extracted. Steam yêu cầu ZIP có tên ID số (ví dụ 123456789.zip), "
                "tra cứu tiêu đề và luôn kèm ID vào tên folder/file ZIP để dễ nhận diện. Đổi tên ZIP "
                "chỉ áp dụng ở chế độ Steam; chế độ manifest chỉ đổi tên folder. Nếu tên folder trùng, "
                "ứng dụng sẽ yêu cầu thay thế, bỏ qua hoặc tạo bản sao."
            ),
            wraplength=700,
        ).pack(anchor="w", padx=(4, 0), pady=(4, 0))
        self._update_rename_zip_state()

        self.progress = ttk.Progressbar(outer, variable=self.progress_var, maximum=100, mode="determinate")
        self.progress.pack(fill=X, pady=(16, 6))
        ttk.Label(outer, textvariable=self.status_var, wraplength=700).pack(anchor="w")

        bottom = ttk.Frame(outer)
        bottom.pack(fill=X, pady=(16, 0))
        self.extract_button = ttk.Button(bottom, text="Giải nén", command=self._start_extraction)
        self.extract_button.pack(side=LEFT)
        ttk.Button(bottom, text="Thoát", command=self.root.destroy).pack(side=LEFT, padx=(8, 0))
        self._build_dashboard(dashboard_tab)
        self._refresh_dashboard(force=True)
        self._build_local_mods_ui(local_mods_tab)
        if self.current_mods_root and self.current_mods_root.is_dir():
            self._scan_local_mods()

    def _update_rename_zip_state(self) -> None:
        steam_mode = self.folder_name_mode_var.get() == "steam"
        if not steam_mode:
            self.rename_zip_var.set(False)
        self.rename_zip_checkbutton.configure(
            state="normal" if steam_mode else "disabled"
        )

    def _make_tree_sortable(self, tree, columns) -> None:
        self._tree_heading_texts[tree] = {
            column: tree.heading(column, "text") for column in columns
        }
        for column in columns:
            tree.heading(
                column,
                command=lambda target=tree, key=column: self._on_tree_heading(target, key),
            )

    def _on_tree_heading(self, tree, column: str) -> None:
        previous = self._tree_sort_state.get(tree)
        reverse = not previous[1] if previous and previous[0] == column else False
        self._tree_sort_state[tree] = (column, reverse)
        for key, label in self._tree_heading_texts.get(tree, {}).items():
            suffix = " ↓" if reverse else " ↑" if key == column else ""
            # Reset non-active headings, and show sort direction on the active one.
            if key != column:
                suffix = ""
            tree.heading(key, text=f"{label}{suffix}")
        self._sort_treeview(tree, column, reverse)

    @staticmethod
    def _sort_treeview(tree, column: str, reverse: bool = False) -> None:
        unknown_values = {"", "unknown", "none", "n/a", "-"}
        known_items = []
        unknown_items = []
        for item in tree.get_children(""):
            value = str(tree.set(item, column) or "").strip()
            if value.casefold() in unknown_values:
                unknown_items.append(item)
            else:
                known_items.append(item)
        known_items.sort(
            key=lambda item: sortable_column_key(tree.set(item, column), column),
            reverse=reverse,
        )
        for index, item in enumerate(known_items + unknown_items):
            tree.move(item, "", index)

    def _reapply_tree_sort(self, tree) -> None:
        state = self._tree_sort_state.get(tree)
        if state:
            self._sort_treeview(tree, state[0], state[1])

    def _build_dashboard(self, parent) -> None:
        header = ttk.Frame(parent)
        header.pack(fill=X, pady=(0, 8))
        ttk.Label(
            header,
            text="Quản lý phiên bản mod",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(side=LEFT)
        ttk.Button(
            header,
            text="Làm mới",
            command=lambda: self._refresh_dashboard(force=True),
        ).pack(side="right")
        ttk.Label(
            parent,
            text="Current là version vừa tải; Old là version trong manifest của mod đã cài trước đó (hoặc bằng Current nếu chưa có bản cũ).",
            wraplength=940,
        ).pack(anchor="w", pady=(0, 6))

        panes = ttk.Panedwindow(parent, orient="vertical")
        panes.pack(fill=BOTH, expand=True)
        table_frame = ttk.Frame(panes)
        log_frame = ttk.Frame(panes)
        panes.add(table_frame, weight=3)
        panes.add(log_frame, weight=2)

        columns = (
            "record_id", "name", "author", "steam_item_id", "manifest_mod_id",
            "last_downloaded_at", "current_version", "old_version",
            "version_status", "steam_updated_at",
        )
        self.dashboard_tree = ttk.Treeview(
            table_frame, columns=columns, show="headings", height=12
        )
        headings = {
            "record_id": ("Log ID", 95),
            "name": ("Mod", 220),
            "author": ("Author", 120),
            "steam_item_id": ("Workshop ID", 105),
            "manifest_mod_id": ("Manifest ID", 120),
            "last_downloaded_at": ("Last downloaded", 175),
            "current_version": ("Current", 100),
            "old_version": ("Old", 90),
            "version_status": ("Status", 130),
            "steam_updated_at": ("Steam Workshop updated", 180),
        }
        for column, (title, width) in headings.items():
            self.dashboard_tree.heading(column, text=title)
            self.dashboard_tree.column(column, width=width, minwidth=75, stretch=False)
        self._make_tree_sortable(self.dashboard_tree, columns)
        tree_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.dashboard_tree.yview)
        tree_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.dashboard_tree.xview)
        self.dashboard_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.dashboard_tree.grid(row=0, column=0, sticky="nsew")
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.dashboard_tree.tag_configure("unknown", foreground="#9a6700")
        self.dashboard_tree.tag_configure("updated", foreground="#b42318")
        self.dashboard_tree.tag_configure("current", foreground="#16794b")
        self.dashboard_tree.tag_configure("downgraded", foreground="#9a6700")

        ttk.Label(log_frame, text="Log hoạt động (tự làm mới khi log thay đổi)").pack(
            anchor="w", pady=(8, 4)
        )
        text_frame = ttk.Frame(log_frame)
        text_frame.pack(fill=BOTH, expand=True)
        self.dashboard_log_text = tk.Text(text_frame, height=10, wrap="none", state="disabled")
        log_y = ttk.Scrollbar(text_frame, orient="vertical", command=self.dashboard_log_text.yview)
        log_x = ttk.Scrollbar(text_frame, orient="horizontal", command=self.dashboard_log_text.xview)
        self.dashboard_log_text.configure(yscrollcommand=log_y.set, xscrollcommand=log_x.set)
        self.dashboard_log_text.grid(row=0, column=0, sticky="nsew")
        log_y.grid(row=0, column=1, sticky="ns")
        log_x.grid(row=1, column=0, sticky="ew")
        text_frame.rowconfigure(0, weight=1)
        text_frame.columnconfigure(0, weight=1)

        self.dashboard_status_var = tk.StringVar(value=f"Log: {self.log_path}")
        ttk.Label(parent, textvariable=self.dashboard_status_var, wraplength=940).pack(
            anchor="w", pady=(6, 0)
        )

    def _refresh_dashboard(self, force: bool = False) -> None:
        try:
            stat_result = self.log_path.stat()
            signature = (stat_result.st_mtime_ns, stat_result.st_size)
        except OSError:
            signature = None
        if not force and signature == self._dashboard_signature:
            return
        self._dashboard_signature = signature

        try:
            records = read_mod_log(self.log_path)
        except OSError as exc:
            records = []
            self.dashboard_status_var.set(f"Không đọc được log {self.log_path}: {exc}")

        latest_by_mod: dict[str, dict] = {}
        for record in records:
            key = (
                record.get("steam_item_id")
                or record.get("manifest_mod_id")
                or record.get("name")
                or record.get("record_id")
            )
            latest_by_mod[str(key)] = record
        rows = sorted(
            latest_by_mod.values(),
            key=lambda record: record.get("last_downloaded_at") or "",
            reverse=True,
        )
        for item in self.dashboard_tree.get_children():
            self.dashboard_tree.delete(item)
        for record in rows:
            status = record.get("version_status") or "Unknown"
            tag = "unknown"
            if status == "Unchanged":
                tag = "current"
            elif status == "Updated":
                tag = "updated"
            elif status == "Downgraded":
                tag = "downgraded"
            values = (
                record.get("record_id") or "Unknown",
                record.get("name") or "Unknown",
                record.get("author") or "Unknown",
                record.get("steam_item_id") or "Unknown",
                record.get("manifest_mod_id") or "Unknown",
                format_local_datetime(record.get("last_downloaded_at")),
                record.get("current_version") or "Unknown",
                record.get("old_version") or "Unknown",
                status,
                format_local_datetime(record.get("steam_updated_at")),
            )
            self.dashboard_tree.insert("", END, values=values, tags=(tag,))
        self._reapply_tree_sort(self.dashboard_tree)

        self.dashboard_log_text.configure(state="normal")
        self.dashboard_log_text.delete("1.0", END)
        for record in records[-200:]:
            line = (
                f"{format_local_datetime(record.get('last_downloaded_at'))} | "
                f"{record.get('name') or 'Unknown'} by {record.get('author') or 'Unknown'} | "
                f"Workshop {record.get('steam_item_id') or 'Unknown'} | "
                f"Current {record.get('current_version') or 'Unknown'} | "
                f"Old {record.get('old_version') or 'Unknown'} "
                f"[{record.get('version_status') or 'Unknown'}] | "
                f"Steam updated {format_local_datetime(record.get('steam_updated_at'))}"
            )
            if record.get("manifest_error"):
                line += f" | {record['manifest_error']}"
            if record.get("steam_lookup_error"):
                line += f" | Steam lookup: {record['steam_lookup_error']}"
            self.dashboard_log_text.insert(END, line + "\n")
        self.dashboard_log_text.configure(state="disabled")
        self.dashboard_log_text.see(END)
        self.dashboard_status_var.set(
            f"{len(rows)} mod • {len(records)} log entries • {self.log_path}"
        )

    def _build_local_mods_ui(self, parent) -> None:
        ttk.Label(
            parent,
            text="Quản lý Mods cục bộ",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            parent,
            text=(
                "Quét các thư mục con trực tiếp trong thư mục Mods. Nếu manifest.xml có Name, "
                "tên đó được ưu tiên hiển thị; cột Tên thư mục luôn giữ tên trên ổ đĩa."
            ),
            wraplength=940,
        ).pack(anchor="w", pady=(0, 10))

        root_row = ttk.Frame(parent)
        root_row.pack(fill=X, pady=(0, 8))
        ttk.Label(root_row, text="Thư mục Mods", width=18).pack(side=LEFT)
        ttk.Entry(root_row, textvariable=self.mods_root_var).pack(
            side=LEFT, fill=X, expand=True, padx=(0, 8)
        )
        ttk.Button(root_row, text="Duyệt…", command=self._browse_local_mods_root).pack(side=LEFT)
        ttk.Button(root_row, text="Quét lại", command=self._scan_local_mods).pack(
            side=LEFT, padx=(8, 0)
        )

        columns = (
            "mod_name", "folder_name", "manifest_id", "author", "mod_version", "manifest_status"
        )
        table_frame = ttk.Frame(parent)
        table_frame.pack(fill=BOTH, expand=True)
        self.local_mod_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=20)
        definitions = {
            "mod_name": ("Tên mod (ưu tiên manifest)", 260),
            "folder_name": ("Tên thư mục", 220),
            "manifest_id": ("Manifest ID", 150),
            "author": ("Author", 180),
            "mod_version": ("ModVersion", 120),
            "manifest_status": ("Manifest", 190),
        }
        for column, (label, width) in definitions.items():
            self.local_mod_tree.heading(column, text=label)
            self.local_mod_tree.column(column, width=width, minwidth=90, stretch=False)
        self._make_tree_sortable(self.local_mod_tree, columns)
        tree_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.local_mod_tree.yview)
        tree_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.local_mod_tree.xview)
        self.local_mod_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.local_mod_tree.grid(row=0, column=0, sticky="nsew")
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.local_mod_tree.tag_configure("missing", foreground="#9a6700")
        self.local_mod_tree.tag_configure("error", foreground="#b42318")
        self.local_mod_tree.tag_configure("name-conflict", foreground="#7a4e00")
        ttk.Label(parent, textvariable=self.local_mod_status_var, wraplength=940).pack(
            anchor="w", pady=(6, 0)
        )

    def _set_current_mods_root(self, root: Path, scan: bool = False) -> None:
        self.current_mods_root = Path(root).expanduser()
        self.mods_root_var.set(str(self.current_mods_root))
        if scan and hasattr(self, "local_mod_tree"):
            self._scan_local_mods()

    def _browse_local_mods_root(self) -> None:
        initial = self.mods_root_var.get().strip() or str(Path.home())
        path = filedialog.askdirectory(
            title="Chọn thư mục Mods cần quét", initialdir=initial, mustexist=True
        )
        if path:
            self._set_current_mods_root(Path(path), scan=True)

    def _scan_local_mods(self) -> None:
        root_text = self.mods_root_var.get().strip()
        if not root_text:
            messagebox.showinfo(
                "Chưa chọn Mods", "Hãy chọn thư mục Mods cần quét.", parent=self.root
            )
            return
        root = Path(root_text).expanduser()
        if not root.is_dir():
            messagebox.showerror(
                "Không tìm thấy thư mục",
                f"Thư mục Mods không tồn tại hoặc không truy cập được:\n{root}",
                parent=self.root,
            )
            return
        self.current_mods_root = root
        for item in self.local_mod_tree.get_children():
            self.local_mod_tree.delete(item)

        try:
            rows = scan_local_mod_directories(root)
        except OSError as exc:
            messagebox.showerror(
                "Không thể quét Mods", f"Không đọc được thư mục {root}: {exc}", parent=self.root
            )
            return
        for row in rows:
            status = row["manifest_status"]
            if status.startswith("Không có"):
                tag = "missing"
            elif status.startswith("Lỗi"):
                tag = "error"
            elif "ưu tiên" in status:
                tag = "name-conflict"
            else:
                tag = ""
            values = (
                row["mod_name"],
                row["folder_name"],
                row.get("manifest_id") or "Unknown",
                row.get("author") or "Unknown",
                row.get("mod_version") or "Unknown",
                status,
            )
            self.local_mod_tree.insert("", END, values=values, tags=(tag,) if tag else ())
        self._reapply_tree_sort(self.local_mod_tree)

        manifest_count = sum(1 for row in rows if row["has_manifest"])
        self.local_mod_status_var.set(
            f"Đã quét {len(rows)} folder trong {root} • {manifest_count} có manifest.xml"
        )

    def _schedule_dashboard_refresh(self) -> None:
        self._refresh_dashboard()
        self.root.after(1500, self._schedule_dashboard_refresh)

    @staticmethod
    def _path_row(parent, label: str, variable: tk.StringVar, browse_command) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=X, pady=5)
        ttk.Label(row, text=label, width=22).pack(side=LEFT)
        ttk.Entry(row, textvariable=variable).pack(side=LEFT, fill=X, expand=True, padx=(0, 8))
        ttk.Button(row, text="Duyệt…", command=browse_command).pack(side=LEFT)

    def _browse_archives(self) -> None:
        paths = filedialog.askopenfilenames(
            title="Chọn một hoặc nhiều file ZIP",
            filetypes=(("ZIP archives", "*.zip"), ("All files", "*.*")),
        )
        if not paths:
            return
        existing = {os.path.normcase(str(path.resolve())) for path in self.archive_paths}
        for item in paths:
            path = Path(item).expanduser()
            key = os.path.normcase(str(path.resolve()))
            if key not in existing:
                self.archive_paths.append(path)
                existing.add(key)
        self._refresh_archive_listbox()

    def _refresh_archive_listbox(self) -> None:
        self.archive_listbox.delete(0, END)
        for path in self.archive_paths:
            self.archive_listbox.insert(END, str(path))

    def _remove_selected_archives(self) -> None:
        indices = set(self.archive_listbox.curselection())
        if indices:
            self.archive_paths = [
                path for index, path in enumerate(self.archive_paths) if index not in indices
            ]
            self._refresh_archive_listbox()

    def _clear_archives(self) -> None:
        self.archive_paths.clear()
        self._refresh_archive_listbox()

    def _browse_destination(self) -> None:
        path = filedialog.askdirectory(title="Chọn thư mục mẹ Mods cho batch này", mustexist=True)
        if path:
            self.destination_var.set(path)
            self._set_current_mods_root(Path(path), scan=True)

    def _start_extraction(self) -> None:
        if self.busy:
            return
        if not self.archive_paths:
            messagebox.showerror(
                "Chưa chọn ZIP", "Hãy chọn một hoặc nhiều file ZIP trước.", parent=self.root
            )
            return
        destination_text = self.destination_var.get().strip()
        archives = list(self.archive_paths)
        if not destination_text:
            selected_folder = filedialog.askdirectory(
                title="Chọn thư mục mẹ Mods cho batch này",
                initialdir=str(archives[0].parent),
                mustexist=True,
            )
            if not selected_folder:
                return
            destination_text = selected_folder
            self.destination_var.set(selected_folder)

        missing = [str(path) for path in archives if not path.is_file()]
        non_zip = [str(path) for path in archives if path.suffix.lower() != ".zip"]
        if missing or non_zip:
            details = missing[0] if missing else non_zip[0]
            messagebox.showerror(
                "File không hợp lệ", f"Không tìm thấy file ZIP hợp lệ:\n{details}", parent=self.root
            )
            return

        name_mode = self.folder_name_mode_var.get()
        use_steam_title = name_mode == "steam"
        use_manifest_name = name_mode == "manifest"
        rename_archives = self.rename_zip_var.get() and use_steam_title
        if use_steam_title or rename_archives:
            invalid = [path.name for path in archives if not re.fullmatch(r"\d+", path.stem)]
            if invalid:
                messagebox.showerror(
                    "Không nhận diện được Workshop ID",
                    "Đặt tên folder theo Steam hoặc đổi tên ZIP yêu cầu tên từng ZIP "
                    "là ID số, ví dụ 3830180473.zip. "
                    f"File không hợp lệ: {invalid[0]}",
                    parent=self.root,
                )
                return

        output_root = Path(destination_text).expanduser()
        self._set_current_mods_root(output_root)
        self.busy = True
        self.extract_button.configure(state="disabled")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set(f"Đang chuẩn bị {len(archives)} ZIP…")
        worker = threading.Thread(
            target=self._prepare_worker,
            args=(archives, output_root, name_mode, rename_archives),
            daemon=True,
        )
        worker.start()

    def _prepare_worker(
        self,
        archives: list[Path],
        output_root: Path,
        name_mode: str,
        rename_archives: bool,
    ) -> None:
        try:
            use_steam_title = name_mode == "steam"
            use_manifest_name = name_mode == "manifest"
            def report(index: int, count: int, archive_name: str) -> None:
                self.events.put(("prepare_progress", index, count, archive_name))

            jobs = prepare_extraction_jobs(
                archives,
                output_root,
                use_steam_title,
                report,
                rename_archives=rename_archives,
                use_manifest_name=use_manifest_name,
            )
            self.events.put(("prepared", jobs))
        except Exception as exc:
            self.events.put(("error", str(exc), traceback.format_exc()))

    def _ask_duplicate_action(self, job: ExtractionJob) -> str:
        dialog = tk.Toplevel(self.root)
        dialog.title("Folder đích đã tồn tại")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.grab_set()
        choice = {"value": "skip"}

        ttk.Label(
            dialog,
            text=(
                f"Folder đích cho {job.archive.name} đã tồn tại:\n\n"
                f"{job.destination}\n\nBạn muốn xử lý thế nào?"
            ),
            justify="left",
            wraplength=500,
            padding=16,
        ).pack(fill=X)
        buttons = ttk.Frame(dialog, padding=(12, 0, 12, 12))
        buttons.pack(fill=X)

        def choose(action: str) -> None:
            choice["value"] = action
            dialog.destroy()

        ttk.Button(
            buttons,
            text="Thay thế folder cũ",
            command=lambda: choose("replace"),
        ).pack(side=LEFT)
        ttk.Button(
            buttons,
            text="Bỏ qua ZIP này",
            command=lambda: choose("skip"),
        ).pack(side=LEFT, padx=(6, 0))
        ttk.Button(
            buttons,
            text="Thêm bản sao",
            command=lambda: choose("copy"),
        ).pack(side=LEFT, padx=(6, 0))
        ttk.Button(
            buttons,
            text="Hủy toàn bộ",
            command=lambda: choose("cancel"),
        ).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", lambda: choose("skip"))
        dialog.wait_window()
        return choice["value"]

    def _resolve_conflicts(self, jobs: list[ExtractionJob]) -> list[ExtractionJob] | None:
        def key(path: Path) -> str:
            return os.path.normcase(os.path.abspath(path))

        planned = {key(job.destination) for job in jobs}
        reserved: set[str] = set()
        resolved: list[ExtractionJob] = []
        for job in jobs:
            destination = job.destination
            destination_key = key(destination)
            collision = destination.exists() or destination_key in reserved
            if collision:
                action = self._ask_duplicate_action(job)
                if action == "cancel":
                    return None
                if action == "skip":
                    continue
                if action == "copy":
                    original_key = destination_key
                    suffix = 1
                    while True:
                        copy_label = " (copy)" if suffix == 1 else f" (copy {suffix})"
                        candidate = destination.with_name(destination.name + copy_label)
                        candidate_key = key(candidate)
                        if (
                            not candidate.exists()
                            and candidate_key not in reserved
                            and candidate_key not in planned
                        ):
                            destination = candidate
                            destination_key = candidate_key
                            break
                        suffix += 1
                elif action == "replace":
                    if destination.is_symlink():
                        raise ValueError(
                            f"Từ chối thay thế symlink để tránh xóa ngoài ý muốn: {destination}"
                        )
                    job.replace_existing = True

            job.destination = destination
            reserved.add(destination_key)
            resolved.append(job)
        return resolved

    def _launch_extraction(self, jobs: list[ExtractionJob]) -> None:
        self.progress.stop()
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set(f"Đang giải nén {len(jobs)} ZIP…")
        worker = threading.Thread(target=self._worker_batch, args=(jobs,), daemon=True)
        worker.start()

    def _worker_batch(self, jobs: list[ExtractionJob]) -> None:
        total_files = 0
        total_bytes = 0
        renamed_archives: list[tuple[str, str]] = []
        try:
            for archive_index, job in enumerate(jobs, start=1):
                self.events.put((
                    "batch_status", archive_index, len(jobs),
                    job.archive.name, job.destination.name,
                ))

                def report(done: int, count: int, byte_done: int, byte_total: int) -> None:
                    self.events.put((
                        "progress", archive_index, len(jobs), done, count,
                        byte_done, byte_total,
                    ))

                try:
                    incoming_manifest = manifest_from_archive(job.archive)
                    previous_manifest = find_existing_mod_manifest(
                        job.destination.parent, job.destination, incoming_manifest
                    )
                    if job.replace_existing and job.destination.exists():
                        if job.destination.is_symlink():
                            raise ValueError("Không thay thế symlink an toàn.")
                        if job.destination.is_dir():
                            shutil.rmtree(job.destination)
                        else:
                            job.destination.unlink()
                    files, size = extract_zip_recovering_folders(
                        job.archive, job.destination, report
                    )
                except Exception as exc:
                    raise RuntimeError(f"Lỗi ở ZIP {job.archive.name}: {exc}") from exc
                total_files += files
                total_bytes += size
                manifest = parse_manifest(job.destination)
                old_version = (
                    previous_manifest.get("current_version")
                    if previous_manifest is not None
                    else manifest.get("current_version")
                )
                record = make_mod_log_record(job, manifest, old_version)
                try:
                    append_mod_log(record, self.log_path)
                except OSError as exc:
                    self.events.put((
                        "warning",
                        f"Đã giải nén {job.archive.name} nhưng không ghi được log: {exc}",
                    ))

                if job.archive_rename_to is not None:
                    try:
                        old_name = job.archive.name
                        rename_file_without_overwrite(job.archive, job.archive_rename_to)
                        renamed_archives.append((old_name, job.archive_rename_to.name))
                    except OSError as exc:
                        self.events.put((
                            "warning",
                            f"Đã giải nén {job.archive.name} nhưng không đổi được tên ZIP "
                            f"thành {job.archive_rename_to.name}: {exc}",
                        ))
            destinations = [str(job.destination) for job in jobs]
            self.events.put((
                "success", len(jobs), total_files, total_bytes, destinations,
                renamed_archives,
            ))
        except Exception as exc:
            self.events.put(("error", str(exc), traceback.format_exc()))

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "prepare_progress":
                    _, index, count, archive_name = event
                    self.status_var.set(
                        f"Đang đọc metadata Workshop {index}/{count}: {archive_name}…"
                    )
                elif kind == "prepared":
                    jobs = event[1]
                    self.status_var.set(f"Đã chuẩn bị {len(jobs)} ZIP; đang kiểm tra folder đích…")
                    try:
                        jobs = self._resolve_conflicts(jobs)
                    except Exception as exc:
                        self._finish()
                        messagebox.showerror("Không xử lý được trùng lặp", str(exc), parent=self.root)
                        continue
                    if jobs is None:
                        self._finish()
                        self.status_var.set("Đã hủy toàn bộ.")
                        continue
                    if not jobs:
                        self._finish()
                        self.status_var.set("Không có ZIP nào cần giải nén.")
                        continue
                    self._launch_extraction(jobs)
                elif kind == "batch_status":
                    _, index, count, archive_name, folder_name = event
                    self.progress.stop()
                    self.progress.configure(mode="indeterminate")
                    self.progress.start(12)
                    self.status_var.set(
                        f"ZIP {index}/{count}: {archive_name} → {folder_name}"
                    )
                elif kind == "progress":
                    _, index, total, done, count, byte_done, byte_total = event
                    self.progress.stop()
                    self.progress.configure(mode="determinate", maximum=max(count, 1))
                    self.progress_var.set(done)
                    self.status_var.set(
                        f"ZIP {index}/{total}: {done}/{count} file — "
                        f"{byte_done:,}/{byte_total:,} byte"
                    )
                elif kind == "success":
                    _, archives_done, files, total_bytes, destinations, renamed_archives = event
                    self._finish()
                    self.destination_var.set("")
                    self._refresh_dashboard(force=True)
                    if self.current_mods_root:
                        self._scan_local_mods()
                    self.status_var.set(
                        f"Hoàn tất: {archives_done} ZIP, {files} file, {total_bytes:,} byte."
                    )
                    preview = "\n".join(destinations[:8])
                    if len(destinations) > 8:
                        preview += f"\n… và {len(destinations) - 8} folder khác"
                    if renamed_archives:
                        renamed_preview = "\n".join(
                            f"{old_name} → {new_name}"
                            for old_name, new_name in renamed_archives[:8]
                        )
                        if len(renamed_archives) > 8:
                            renamed_preview += f"\n… và {len(renamed_archives) - 8} ZIP khác"
                        preview += f"\n\nFile ZIP đã đổi tên:\n{renamed_preview}"
                    messagebox.showinfo(
                        "Giải nén hoàn tất",
                        f"Đã giải nén {archives_done} ZIP ({files} file) vào:\n\n{preview}",
                        parent=self.root,
                    )
                elif kind == "warning":
                    messagebox.showwarning("Cảnh báo log", event[1], parent=self.root)
                elif kind == "error":
                    _, error, details = event
                    self._finish()
                    self.status_var.set("Không thể hoàn tất thao tác ZIP.")
                    messagebox.showerror(
                        "Lỗi giải nén",
                        f"{error}\n\nChi tiết kỹ thuật đã được in ra console nếu có.",
                        parent=self.root,
                    )
                    if sys.stderr is not None:
                        print(details, file=sys.stderr)
        except queue.Empty:
            pass
        self.root.after(120, self._poll_events)

    def _finish(self) -> None:
        self.busy = False
        self.progress.stop()
        self.progress.configure(mode="determinate", maximum=100)
        self.progress_var.set(0)
        self.extract_button.configure(state="normal")


def resource_path(relative_path: str) -> Path:
    """Resolve bundled assets both from source and from a PyInstaller one-file app."""
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return bundle_root / relative_path


def main() -> None:
    if tk is None:
        raise SystemExit(
            "Không tìm thấy Tkinter. Hãy dùng bản Python có cài Tkinter "
            "(Python chính thức trên Windows thường đã có sẵn)."
        )
    root = tk.Tk()
    try:
        root.iconbitmap(default=str(resource_path("assets/zip_folder_repair.ico")))
    except tk.TclError:
        # The executable icon is still embedded even if the window manager
        # doesn't support setting an ICO as the Tk window icon.
        pass
    ZipExtractorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
