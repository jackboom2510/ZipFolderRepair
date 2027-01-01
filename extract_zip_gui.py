#!/usr/bin/env python3
"""Tkinter GUI to safely extract ZIPs with zero-byte folder entries mislabelled as files.

Run with: python extract_zip_gui.py
Requires only Python's standard library (including Tkinter).
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import stat
import sys
import threading
import traceback
import unicodedata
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
    from tkinter import BOTH, END, LEFT, RIGHT, X, filedialog, messagebox, ttk
except ImportError:  # Tkinter is optional on some Linux Python distributions.
    tk = None
    BOTH = LEFT = RIGHT = X = None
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
    archive_parts: list[Path] = field(default_factory=list)
    archive_rename_targets: list[Path | None] = field(default_factory=list)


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


def group_split_archives(archive_paths: list[Path]) -> list[list[Path]]:
    """Group selected ``name (n).zip`` parts with their unnumbered first ZIP."""
    by_location: dict[tuple[str, str], list[tuple[int, Path]]] = {}
    for archive in archive_paths:
        match = re.fullmatch(r"(.+) \(([1-9]\d*)\)", archive.stem)
        if match:
            base = match.group(1)
            part_number = int(match.group(2))
            key = (os.path.normcase(str(archive.parent.resolve())).casefold(), base.casefold())
            by_location.setdefault(key, []).append((part_number, archive))

    first_by_location = {
        (os.path.normcase(str(archive.parent.resolve())).casefold(), archive.stem.casefold()): archive
        for archive in archive_paths
        if not re.fullmatch(r"(.+) \(([1-9]\d*)\)", archive.stem)
    }
    groups_by_first: dict[Path, list[Path]] = {}
    for key, numbered_parts in by_location.items():
        first = first_by_location.get(key)
        if first is None:
            names = ", ".join(path.name for _, path in sorted(numbered_parts))
            raise ValueError(
                f"Thiếu file ZIP đầu tiên '{numbered_parts[0][1].stem.rsplit(' (', 1)[0]}.zip' "
                f"cho các phần: {names}. Hãy chọn cả file không có số thứ tự."
            )
        numbered_parts.sort(key=lambda item: item[0])
        numbers = [number for number, _path in numbered_parts]
        expected = list(range(1, numbers[-1] + 1))
        if numbers != expected:
            missing = sorted(set(expected) - set(numbers))
            raise ValueError(
                f"Thiếu phần ZIP số {', '.join(map(str, missing))} cho '{first.stem}'."
            )
        groups_by_first[first] = [first, *(path for _, path in numbered_parts)]

    consumed = {part for parts in groups_by_first.values() for part in parts}
    groups: list[list[Path]] = []
    for archive in archive_paths:
        if archive in consumed:
            if archive in groups_by_first:
                groups.append(groups_by_first[archive])
            continue
        groups.append([archive])
    return groups


def prepare_extraction_jobs(
    archive_paths: list[Path],
    output_root: Path,
    use_steam_title: bool,
    progress=None,
    rename_archives: bool = False,
    use_manifest_name: bool = False,
    use_smart_name: bool = False,
) -> list[ExtractionJob]:
    """Build one output folder per mod; numbered split ZIPs share one job."""
    archive_groups = group_split_archives(archive_paths)
    for parts in archive_groups:
        if len(parts) < 2:
            continue
        manifests = [manifest_from_archive(part) for part in parts]
        known_ids = {
            str(manifest.get("manifest_id") or "").strip().casefold()
            for manifest in manifests
            if manifest.get("manifest_id")
        }
        if len(known_ids) > 1:
            raise ValueError(
                "Các ZIP được đánh dấu là nhiều phần nhưng Manifest ID không khớp: "
                + ", ".join(part.name for part in parts)
            )
    metadata_cache: dict[str, dict] = {}
    used_names: set[str] = set()
    jobs: list[ExtractionJob] = []
    reserved_archive_paths = {
        os.path.normcase(str(path.resolve())).casefold() for path in archive_paths
    }
    enabled_modes = sum((use_steam_title, use_manifest_name, use_smart_name))
    if enabled_modes > 1:
        raise ValueError("Chỉ có thể chọn một nguồn tên folder.")
    if rename_archives and not enabled_modes:
        raise ValueError("Hãy chọn chế độ tên Steam, tự động hoặc manifest để đổi tên ZIP.")

    for index, archive_parts in enumerate(archive_groups, start=1):
        archive = archive_parts[0]
        workshop_id = archive.stem if re.fullmatch(r"\d+", archive.stem) else None
        if use_steam_title and workshop_id is None:
            raise ValueError(
                f"Không thể dùng tên Steam: ZIP '{archive.name}' không có Workshop ID dạng số."
            )

        metadata: dict = {}
        if workshop_id:
            if progress:
                progress(index, len(archive_groups), archive.name)
            if workshop_id not in metadata_cache:
                try:
                    metadata_cache[workshop_id] = fetch_steam_workshop_details(workshop_id)
                except Exception as exc:
                    metadata_cache[workshop_id] = {"lookup_error": str(exc)}
            metadata = metadata_cache[workshop_id]

        title = metadata.get("title")
        manifest_name = None
        resolved_name = title
        if use_steam_title:
            if not title:
                raise RuntimeError(
                    metadata.get("lookup_error")
                    or f"Không có tên Steam cho Workshop ID {workshop_id}."
                )
            base_name = safe_workshop_name(title, workshop_id or archive.stem)
            resolved_name = title
        elif use_smart_name and workshop_id and title:
            base_name = safe_workshop_name(title, workshop_id)
            resolved_name = title
        elif use_manifest_name or use_smart_name:
            manifest_name, _manifest_error = manifest_name_from_archive(archive)
            if manifest_name:
                base_name = safe_folder_name(manifest_name, archive.stem)
                resolved_name = manifest_name
            else:
                # Smart/manifest modes fall back to the original ZIP stem when
                # there is no usable manifest Name.
                base_name = safe_folder_name(archive.stem, archive.stem)
                resolved_name = archive.stem
        else:
            base_name = safe_folder_name(archive.stem, archive.stem)
            resolved_name = archive.stem

        archive_name_stem = base_name
        candidate = base_name
        suffix = 2
        while candidate.casefold() in used_names:
            candidate = f"{base_name} ({suffix})"
            suffix += 1
        used_names.add(candidate.casefold())

        archive_rename_to = None
        archive_rename_targets: list[Path] = []
        if rename_archives:
            for part in archive_parts:
                part_match = re.fullmatch(r"(.+) \(([1-9]\d*)\)", part.stem)
                part_suffix = f" ({part_match.group(2)})" if part_match else ""
                target = part.with_name(f"{archive_name_stem}{part_suffix}.zip")
                rename_key = os.path.normcase(str(target.resolve())).casefold()
                current_key = os.path.normcase(str(part.resolve())).casefold()
                if rename_key == current_key:
                    archive_rename_targets.append(None)
                elif rename_key in reserved_archive_paths or target.exists():
                    # Keep the original name rather than risk collapsing two
                    # numbered chunks onto an existing archive.
                    archive_rename_targets.append(None)
                else:
                    reserved_archive_paths.add(rename_key)
                    archive_rename_targets.append(target)
            archive_rename_to = archive_rename_targets[0]

        jobs.append(
            ExtractionJob(
                archive, output_root / candidate, resolved_name, metadata,
                archive_rename_to=archive_rename_to,
                archive_parts=archive_parts,
                archive_rename_targets=archive_rename_targets,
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


def _manifest_root_parts(archive_path: str | os.PathLike[str]) -> tuple[str, ...]:
    """Find wrapper components above the manifest in an archive, if any."""
    with zipfile.ZipFile(archive_path, "r") as archive:
        members, _directories = _inspect_archive(archive)
    manifest_members = [
        member for member in members
        if not member.is_directory and member.parts[-1].casefold() == "manifest.xml"
    ]
    manifest_members.sort(
        key=lambda member: (len(member.parts), tuple(part.casefold() for part in member.parts))
    )
    return manifest_members[0].parts[:-1] if manifest_members else ()


def extract_zip_recovering_folders(
    archive_path: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    progress=None,
    root_parts_override: tuple[str, ...] | None = None,
) -> tuple[int, int]:
    """Extract a ZIP, inferring directories from descendant member paths.

    Returns (number_of_files_written, total_uncompressed_bytes).
    """
    archive_path = Path(archive_path)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()

    with zipfile.ZipFile(archive_path, "r") as archive:
        members, _directories = _inspect_archive(archive)

        # Workshop archives often add one or more wrapper folders around the
        # actual mod. Use the directory containing the chosen manifest as the
        # extraction root, keeping its siblings and descendants together while
        # dropping only the wrappers above it.
        manifest_members = [
            member for member in members
            if not member.is_directory and member.parts[-1].casefold() == "manifest.xml"
        ]
        manifest_members.sort(key=lambda member: (len(member.parts), tuple(p.casefold() for p in member.parts)))
        root_parts = (
            root_parts_override if root_parts_override is not None
            else manifest_members[0].parts[:-1] if manifest_members else ()
        )
        selected_members = [
            member for member in members
            if member.parts[:len(root_parts)] == root_parts
            and len(member.parts) > len(root_parts)
        ]
        relative_members = [
            (member, member.parts[len(root_parts):]) for member in selected_members
        ]
        directories: set[tuple[str, ...]] = set()
        for member, relative_parts in relative_members:
            if member.is_directory:
                directories.add(relative_parts)
            else:
                for part_index in range(1, len(relative_parts)):
                    directories.add(relative_parts[:part_index])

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
            (member, relative_parts)
            for member, relative_parts in relative_members
            if not member.is_directory and relative_parts not in directories
        ]
        total_bytes = sum(member.info.file_size for member, _parts in files)
        written = 0
        bytes_written = 0

        for member, relative_parts in files:
            output_path = destination.joinpath(*relative_parts)
            make_directory(relative_parts[:-1])
            resolved = output_path.resolve()
            if os.path.commonpath((str(root), str(resolved))) != str(root):
                raise ValueError(f"Đường dẫn thoát khỏi thư mục đích: {'/'.join(relative_parts)}")
            if output_path.is_symlink():
                raise ValueError(f"File đích là symlink, đã từ chối ghi: {output_path}")

            with archive.open(member.info, "r") as source, output_path.open("wb") as target:
                shutil.copyfileobj(source, target)
            written += 1
            bytes_written += member.info.file_size
            if progress:
                progress(written, len(files), bytes_written, total_bytes)

    return written, total_bytes


def extract_archive_group(
    archive_paths: list[Path], destination: Path, progress=None,
) -> tuple[int, int]:
    """Extract a base ZIP and its numbered pieces into one mod directory."""
    if not archive_paths:
        return 0, 0
    if len(archive_paths) > 1:
        known_ids = set()
        for part in archive_paths:
            manifest_id = manifest_from_archive(part).get("manifest_id")
            if manifest_id:
                known_ids.add(str(manifest_id).strip().casefold())
        if len(known_ids) > 1:
            raise ValueError("Manifest ID không khớp giữa các phần ZIP.")
        root_parts = _manifest_root_parts(archive_paths[0])
    else:
        root_parts = None

    total_files = total_bytes = 0
    for part in archive_paths:
        files, byte_count = extract_zip_recovering_folders(
            part, destination, progress, root_parts_override=root_parts
        )
        total_files += files
        total_bytes += byte_count
    return total_files, total_bytes


def find_manifest(mod_folder: Path) -> Path | None:
    try:
        matches = sorted(
            (path for path in mod_folder.rglob("*") if path.is_file() and path.name.casefold() == "manifest.xml"),
            key=lambda path: path.relative_to(mod_folder).as_posix().casefold(),
        )
    except OSError:
        return None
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
            "has_manifest_name": bool(manifest_name),
            "folder_path": str(folder),
            "duplicate_warning": None,
            "duplicate_versions": [],
        })

    duplicate_groups: dict[tuple[str, str], list[dict]] = {}
    for row in results:
        manifest_id = (row.get("manifest_id") or "").strip().casefold()
        manifest_name = (row.get("mod_name") or "").strip().casefold()
        if manifest_id:
            identity = ("id", manifest_id)
        elif row.get("has_manifest_name") and manifest_name:
            identity = ("name", manifest_name)
        else:
            continue
        duplicate_groups.setdefault(identity, []).append(row)

    for group in duplicate_groups.values():
        versions = sorted({
            (row.get("mod_version") or "Unknown").strip()
            for row in group
        }, key=str.casefold)
        if len(group) < 2 or len({version.casefold() for version in versions}) < 2:
            continue
        mod_name = group[0].get("mod_name") or group[0].get("folder_name")
        folders = ", ".join(
            f"{row['folder_name']} ({row.get('mod_version') or 'Unknown'})"
            for row in group
        )
        warning = (
            f"Mod trùng lặp: {mod_name} — nhiều version ({', '.join(versions)}): {folders}"
        )
        for row in group:
            row["duplicate_warning"] = warning
            row["duplicate_versions"] = versions
    return results


def filter_latin_text(value: str) -> str:
    """Remove Han, Hangul, punctuation, and symbols except useful () and [] groups."""
    han_ranges = (
        (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
        (0x20000, 0x2FA1F), (0x30000, 0x323AF),
    )
    hangul_ranges = (
        (0x1100, 0x11FF), (0x3130, 0x318F), (0xA960, 0xA97F),
        (0xAC00, 0xD7AF), (0xD7B0, 0xD7FF),
    )
    opening_to_closing = {"(": ")", "[": "]"}
    closing_to_opening = {closing: opening for opening, closing in opening_to_closing.items()}

    def is_filtered_script(character: str) -> bool:
        codepoint = ord(character)
        return any(start <= codepoint <= end for start, end in han_ranges + hangul_ranges)

    def is_word_character(character: str) -> bool:
        return (
            unicodedata.category(character)[0] in {"L", "N", "M"}
            and not is_filtered_script(character)
        )

    # Keep bracketed groups as structured nodes until filtering tells us whether
    # any searchable/displayable content survives inside each pair.
    root: list[object] = []
    stack: list[tuple[str, list[object]]] = [("", root)]
    for character in str(value or ""):
        if character in opening_to_closing:
            stack.append((character, []))
        elif character in closing_to_opening:
            if len(stack) > 1 and stack[-1][0] == closing_to_opening[character]:
                opening, body = stack.pop()
                stack[-1][1].append((opening, character, body))
            else:
                stack[-1][1].append(character)
        else:
            stack[-1][1].append(character)

    # An unmatched opening bracket is treated like punctuation; keep its body.
    while len(stack) > 1:
        _, body = stack.pop()
        stack[-1][1].extend(body)

    def filter_plain(text: str) -> str:
        cleaned: list[str] = []
        for index, character in enumerate(text):
            if is_filtered_script(character):
                continue
            if character.isspace():
                cleaned.append(" ")
            elif (
                character == "-"
                and index > 0
                and index + 1 < len(text)
                and is_word_character(text[index - 1])
                and is_word_character(text[index + 1])
            ):
                cleaned.append(character)
            elif unicodedata.category(character)[0] in {"P", "S"}:
                # Keep word boundaries when removing punctuation and symbols.
                cleaned.append(" ")
            elif unicodedata.category(character)[0] != "C":
                cleaned.append(character)
        return re.sub(r"\s+", " ", "".join(cleaned)).strip()

    def render_preserving_bracket_content(nodes: list[object]) -> str:
        """Keep punctuation/symbols inside a retained pair; still strip Han/Hangul."""
        output: list[str] = []
        plain: list[str] = []

        def flush_plain() -> None:
            if plain:
                output.append("".join(
                    character for character in plain
                    if not any(
                        start <= ord(character) <= end
                        for start, end in han_ranges + hangul_ranges
                    ) and unicodedata.category(character)[0] != "C"
                ))
                plain.clear()

        for node in nodes:
            if isinstance(node, tuple):
                flush_plain()
                opening, closing, body_nodes = node
                if render(body_nodes).strip():
                    body = render_preserving_bracket_content(body_nodes).strip()
                    output.append(opening + body + closing)
            else:
                plain.append(str(node))
        flush_plain()
        return "".join(output)

    def render(nodes: list[object]) -> str:
        output: list[str] = []
        plain: list[str] = []

        def flush_plain() -> None:
            if plain:
                output.append(filter_plain("".join(plain)))
                plain.clear()

        for node in nodes:
            if isinstance(node, tuple):
                flush_plain()
                opening, closing, body_nodes = node
                body = render(body_nodes)
                if body.strip():
                    preserved_body = render_preserving_bracket_content(body_nodes)
                    output.append(opening + preserved_body.strip() + closing)
            else:
                plain.append(str(node))
        flush_plain()
        return re.sub(r"\s+", " ", " ".join(part for part in output if part)).strip()

    filtered = render(root)
    while len(filtered) >= 2 and filtered[0] in opening_to_closing:
        expected_closing = opening_to_closing[filtered[0]]
        bracket_stack = [expected_closing]
        matching_close = None
        for index, character in enumerate(filtered[1:], start=1):
            if character in opening_to_closing:
                bracket_stack.append(opening_to_closing[character])
            elif character in closing_to_opening:
                if not bracket_stack or character != bracket_stack[-1]:
                    break
                bracket_stack.pop()
                if not bracket_stack:
                    matching_close = index
                    break
        if matching_close != len(filtered) - 1:
            break
        filtered = filtered[1:-1].strip()
    return filtered

def display_mod_name(name: str, filter_latin: bool = False) -> str:
    """Filter the display name only; preserve the source if no Latin text remains."""
    original = str(name or "")
    if not filter_latin:
        return original
    displayed = filter_latin_text(original)
    return displayed if displayed else original


def sortable_column_key(value: str, column: str, latin_only: bool = False):
    """Natural, case-insensitive key used by clickable Treeview headers."""
    text = str(value or "").strip()
    if latin_only:
        text = filter_latin_text(text)
    if column in {"current_version", "old_version", "mod_version"}:
        pieces = re.findall(r"\d+|[A-Za-z]+", text)
        if any(piece.isdigit() for piece in pieces):
            return (0, tuple((0, int(piece)) if piece.isdigit() else (1, piece.casefold()) for piece in pieces))
    if column in {"steam_item_id", "manifest_id"} and text.isdigit():
        return (0, int(text))
    if column in {"last_downloaded_at", "steam_updated_at"}:
        match = re.fullmatch(r"(\d{2})/(\d{2}) @ (\d{1,2}):(\d{2}) (am|pm)", text.casefold())
        if match:
            day, month, hour, minute = map(int, match.groups()[:4])
            meridiem = match.group(5)
            hour = hour % 12 + (12 if meridiem == "pm" else 0)
            return (0, (month, day, hour, minute))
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
    manifest_path = manifest.get("manifest_path")
    manifest_file = (
        str(manifest_path).replace("\\", "/").rsplit("/", 1)[-1]
        if manifest_path else None
    )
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
        # Keep display/log details useful without recording the user's account
        # name through absolute profile paths.
        "archive_path": job.archive.name,
        "mod_folder": job.destination.name,
        "manifest_path": manifest_file,
        "manifest_error": manifest.get("manifest_error"),
    }


def get_log_path() -> Path:
    """Store the persistent log outside the selected Mods output folders."""
    return Path.home() / ".zip_folder_repair" / "mods_log.jsonl"


def get_config_path() -> Path:
    """Store app preferences next to the local activity log."""
    return Path.home() / ".zip_folder_repair" / "config.json"


def load_app_config(config_path: Path | None = None) -> dict:
    path = config_path or get_config_path()
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_app_config(config: dict, config_path: Path | None = None) -> Path:
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        temp_path.write_text(
            json.dumps(config, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    except OSError:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise
    return path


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


_TkFrameBase = tk.Frame if tk is not None else object
_TkCanvasBase = tk.Canvas if tk is not None else object


def _rounded_polygon_points(width: int, height: int, radius: int) -> list[float]:
    radius = min(radius, width // 2, height // 2)
    points = [(radius, 0), (width - radius, 0)]
    arcs = (
        (width - radius, radius, -90, 0),
        (width - radius, height - radius, 0, 90),
        (radius, height - radius, 90, 180),
        (radius, radius, 180, 270),
    )
    for center_x, center_y, start, end in arcs:
        for angle in range(start, end + 1, 15):
            radians = angle * math.pi / 180
            points.append((
                center_x + radius * math.cos(radians),
                center_y + radius * math.sin(radians),
            ))
    return [coordinate for point in points for coordinate in point]


class RoundedPanel(_TkFrameBase):
    """A lightweight rounded card container drawn with a Canvas."""

    def __init__(
        self,
        master,
        *,
        app_background: str,
        surface: str,
        border: str,
        radius: int = 14,
        **kwargs,
    ):
        if tk is None:
            raise RuntimeError("Tkinter is required to create the desktop UI.")
        super().__init__(master, bg=app_background, bd=0, highlightthickness=0, **kwargs)
        self._app_background = app_background
        self._surface = surface
        self._border = border
        self._radius = radius
        self._canvas = tk.Canvas(
            self, bg=app_background, bd=0, highlightthickness=0, takefocus=0
        )
        self._canvas.place(x=0, y=0, relwidth=1, relheight=1)
        self._canvas.bind("<Configure>", self._draw_shape)
        self.content = tk.Frame(self, bg=surface, bd=0, highlightthickness=0)
        self.content.pack(fill=BOTH, expand=True, padx=radius, pady=radius)

    def set_colors(self, surface: str, border: str) -> None:
        self._surface = surface
        self._border = border
        self.content.configure(bg=surface)
        self._draw_shape()

    def _draw_shape(self, event=None) -> None:
        width = max(getattr(event, "width", self.winfo_width()), 1)
        height = max(getattr(event, "height", self.winfo_height()), 1)
        coordinates = _rounded_polygon_points(width, height, self._radius)
        self._canvas.delete("card")
        self._canvas.create_polygon(
            coordinates, fill=self._surface, outline=self._border,
            width=1, tags="card",
        )


class RoundedButton(_TkCanvasBase):
    """Canvas button with a rounded fill and click/keyboard support."""

    def __init__(
        self,
        master,
        text: str,
        command,
        *,
        width: int = 120,
        height: int = 38,
        canvas_background: str,
        background: str,
        foreground: str,
        border: str,
        hover_background: str,
        radius: int = 9,
        bold: bool = False,
    ):
        if tk is None:
            raise RuntimeError("Tkinter is required to create the desktop UI.")
        super().__init__(
            master, width=width, height=height, bg=canvas_background,
            bd=0, highlightthickness=0, takefocus=1,
        )
        self._text = text
        self._command = command
        self._button_width = width
        self._button_height = height
        self._background = background
        self._foreground = foreground
        self._border = border
        self._hover_background = hover_background
        self._radius = radius
        self._bold = bold
        self._enabled = True
        self._hovered = False
        self.bind("<Configure>", lambda _event: self._draw())
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)
        self.bind("<Return>", self._on_click)
        self.bind("<space>", self._on_click)
        self._draw()

    def _draw(self) -> None:
        self.delete("all")
        width = max(self.winfo_width(), self._button_width)
        height = max(self.winfo_height(), self._button_height)
        fill = self._hover_background if self._hovered and self._enabled else self._background
        foreground = self._foreground if self._enabled else "#9A9892"
        border = self._border if self._enabled else "#E5E3DE"
        self.create_polygon(
            _rounded_polygon_points(width - 1, height - 1, self._radius),
            fill=fill, outline=border, width=1, tags="button-shape",
        )
        self.create_text(
            width / 2, height / 2, text=self._text, fill=foreground,
            font=("Segoe UI", 9, "bold" if self._bold else "normal"),
            tags="button-label",
        )

    def _on_enter(self, _event=None) -> None:
        self._hovered = True
        self._draw()

    def _on_leave(self, _event=None) -> None:
        self._hovered = False
        self._draw()

    def _on_click(self, _event=None) -> None:
        if self._enabled:
            self._command()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()


class ZipExtractorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("ZipFolderRepair")
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self.config_path = get_config_path()
        self.app_config = load_app_config(self.config_path)
        self._config_save_after = None
        self._saved_geometry = self.app_config.get("window_geometry")
        if not isinstance(self._saved_geometry, str) or not re.fullmatch(
            r"\d+x\d+(?:[+-]\d+){0,2}", self._saved_geometry
        ):
            self._saved_geometry = None

        saved_archives = self.app_config.get("archives", [])
        self.archive_paths: list[Path] = []
        if isinstance(saved_archives, list):
            for item in saved_archives:
                if isinstance(item, str):
                    candidate = Path(item).expanduser()
                    if candidate.is_file() and candidate.suffix.lower() == ".zip":
                        self.archive_paths.append(candidate)

        self.log_path = get_log_path()
        self._dashboard_signature = None
        self._tree_sort_state: dict[object, tuple[str, bool]] = {}
        self._tree_heading_texts: dict[object, dict[str, str]] = {}
        self._table_rows: dict[str, list[tuple[tuple, str, str]]] = {}
        self._table_trees: dict[str, object] = {}
        self._table_search_vars: dict[str, tk.StringVar] = {}
        self._table_latin_vars: dict[str, tk.BooleanVar] = {}
        self._table_count_vars: dict[str, tk.StringVar] = {}
        self._table_column_vars: dict[str, dict[str, tk.BooleanVar]] = {}
        self._visible_columns_config = self.app_config.get("visible_columns", {})
        if not isinstance(self._visible_columns_config, dict):
            self._visible_columns_config = {}
        try:
            self._visible_columns_version = int(
                self.app_config.get("visible_columns_version", 0) or 0
            )
        except (TypeError, ValueError):
            self._visible_columns_version = 0
        if self._visible_columns_version < 2:
            for saved_columns in self._visible_columns_config.values():
                if isinstance(saved_columns, list) and "stt" not in saved_columns:
                    saved_columns.append("stt")
            self._visible_columns_version = 2
        self.current_mods_root: Path | None = None

        saved_mods_root = self.app_config.get("mods_root", "")
        saved_local_root = self.app_config.get("local_mods_root") or saved_mods_root
        if not isinstance(saved_mods_root, str):
            saved_mods_root = ""
        if not isinstance(saved_local_root, str):
            saved_local_root = saved_mods_root
        self.mods_root_var = tk.StringVar(value=saved_local_root)
        self.local_mod_status_var = tk.StringVar(value="Chọn thư mục Mods rồi nhấn Quét.")
        self.local_duplicate_warning_var = tk.StringVar(value="")
        if saved_local_root and Path(saved_local_root).is_dir():
            self.current_mods_root = Path(saved_local_root).expanduser()
        for record in reversed(read_mod_log(self.log_path)):
            if self.current_mods_root is not None:
                break
            mod_folder = record.get("mod_folder")
            if mod_folder and Path(mod_folder).is_absolute():
                candidate_root = Path(mod_folder).parent
                if candidate_root.is_dir():
                    self.current_mods_root = candidate_root
                    if not saved_local_root:
                        self.mods_root_var.set(str(candidate_root))
                    break

        destination = saved_mods_root or saved_local_root
        if not destination and self.current_mods_root:
            destination = str(self.current_mods_root)
        self.destination_var = tk.StringVar(value=destination)
        saved_mode = self.app_config.get("folder_name_mode", "smart")
        if saved_mode not in {"smart", "manifest", "steam", "archive"}:
            saved_mode = "smart"
        self.folder_name_mode_var = tk.StringVar(value=saved_mode)
        self.rename_zip_var = tk.BooleanVar(
            value=bool(self.app_config.get("rename_zip", False))
            and saved_mode in {"smart", "manifest", "steam"}
        )
        self.status_var = tk.StringVar(value="Chọn file ZIP để bắt đầu.")
        self.progress_var = tk.DoubleVar(value=0)
        self.destination_var.trace_add("write", self._queue_config_save)
        self.mods_root_var.trace_add("write", self._queue_config_save)

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._poll_events)
        self.root.after(1500, self._schedule_dashboard_refresh)

    def _queue_config_save(self, *_args) -> None:
        if self._config_save_after is not None:
            try:
                self.root.after_cancel(self._config_save_after)
            except tk.TclError:
                pass
        self._config_save_after = self.root.after(350, self._save_config)

    def _save_config(self) -> None:
        self._config_save_after = None
        try:
            geometry = self.root.winfo_geometry()
        except tk.TclError:
            geometry = self._saved_geometry
        config = {
            "mods_root": self.destination_var.get().strip(),
            "local_mods_root": self.mods_root_var.get().strip(),
            "folder_name_mode": self.folder_name_mode_var.get(),
            "rename_zip": bool(self.rename_zip_var.get()),
            "archives": [str(path) for path in self.archive_paths],
            "window_geometry": geometry,
            "visible_columns": {
                table_key: [column for column, variable in variables.items() if variable.get()]
                for table_key, variables in self._table_column_vars.items()
            },
            "visible_columns_version": self._visible_columns_version,
        }
        try:
            save_app_config(config, self.config_path)
            self.app_config = config
        except OSError:
            # Keep the UI usable if the user's profile directory is read-only.
            pass

    def _on_close(self) -> None:
        if self._config_save_after is not None:
            try:
                self.root.after_cancel(self._config_save_after)
            except tk.TclError:
                pass
            self._config_save_after = None
        self._save_config()
        self.root.destroy()

    def _configure_theme(self) -> None:
        self.colors = {
            "app": "#F7F6F3",
            "sidebar": "#F1F0EC",
            "surface": "#FFFFFF",
            "text": "#252422",
            "muted": "#77756F",
            "border": "#E5E3DE",
            "accent": "#C15F3C",
            "accent_hover": "#A94F31",
            "accent_soft": "#F9EEE9",
            "selected": "#ECEAE5",
        }
        self.root.configure(bg=self.colors["app"])
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=self.colors["app"])
        style.configure("App.TFrame", background=self.colors["app"])
        style.configure("Card.TFrame", background=self.colors["surface"])
        style.configure(
            "TLabel", background=self.colors["app"], foreground=self.colors["text"],
            font=("Segoe UI", 10),
        )
        style.configure(
            "Muted.TLabel", background=self.colors["app"], foreground=self.colors["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "Card.TLabel", background=self.colors["surface"], foreground=self.colors["text"],
            font=("Segoe UI", 10),
        )
        style.configure(
            "TLabelframe", background=self.colors["surface"], bordercolor=self.colors["border"],
            relief="solid", borderwidth=1,
        )
        style.configure(
            "TLabelframe.Label", background=self.colors["surface"], foreground=self.colors["text"],
            font=("Segoe UI", 10, "bold"),
        )
        style.configure(
            "Card.TLabelframe", background=self.colors["surface"], bordercolor=self.colors["border"],
            relief="solid", borderwidth=1,
        )
        style.configure(
            "Card.TLabelframe.Label", background=self.colors["surface"],
            foreground=self.colors["text"], font=("Segoe UI", 10, "bold"),
        )
        style.configure(
            "TButton", background=self.colors["surface"], foreground=self.colors["text"],
            bordercolor=self.colors["border"], padding=(12, 8), font=("Segoe UI", 9),
        )
        style.map(
            "TButton",
            background=[("active", self.colors["selected"]), ("disabled", self.colors["sidebar"])],
            foreground=[("disabled", self.colors["muted"])],
        )
        style.configure(
            "Accent.TButton", background=self.colors["accent"], foreground="#FFFFFF",
            bordercolor=self.colors["accent"], padding=(15, 9), font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("active", self.colors["accent_hover"]), ("disabled", self.colors["border"])],
            foreground=[("disabled", self.colors["muted"])],
        )
        style.configure(
            "TEntry", fieldbackground=self.colors["surface"], foreground=self.colors["text"],
            bordercolor=self.colors["border"], padding=8,
        )
        style.configure(
            "TProgressbar", background=self.colors["accent"], troughcolor=self.colors["border"],
            bordercolor=self.colors["app"], thickness=8,
        )
        style.configure(
            "Treeview", background=self.colors["surface"], fieldbackground=self.colors["surface"],
            foreground=self.colors["text"], rowheight=32, borderwidth=0,
            font=("Segoe UI", 9),
        )
        style.configure(
            "Treeview.Heading", background=self.colors["sidebar"], foreground=self.colors["muted"],
            relief="flat", padding=(8, 9), font=("Segoe UI", 9, "bold"),
        )
        style.map(
            "Treeview.Heading", background=[("active", self.colors["selected"])],
            foreground=[("active", self.colors["text"])],
        )
        style.configure(
            "Vertical.TScrollbar", background=self.colors["sidebar"], troughcolor=self.colors["app"],
            bordercolor=self.colors["app"], arrowsize=12,
        )

    def _build_ui(self) -> None:
        self._configure_theme()
        self.root.title("ZipFolderRepair")
        self.root.geometry(self._saved_geometry or "1180x800")
        self.root.minsize(760, 640)

        shell = tk.Frame(self.root, bg=self.colors["app"])
        shell.pack(fill=BOTH, expand=True)
        sidebar = tk.Frame(shell, bg=self.colors["sidebar"], width=220)
        self.sidebar = sidebar
        sidebar.pack(side=LEFT, fill="y")
        sidebar.pack_propagate(False)
        main = tk.Frame(shell, bg=self.colors["app"])
        main.pack(side=LEFT, fill=BOTH, expand=True)

        brand = tk.Frame(sidebar, bg=self.colors["sidebar"])
        self.brand = brand
        brand.pack(fill=X, padx=18, pady=(24, 28))
        self.brand_mark = tk.Label(
            brand, text="Z", bg=self.colors["accent"], fg="#FFFFFF",
            font=("Segoe UI", 15, "bold"), width=2, height=1,
        )
        self.brand_mark.pack(side=LEFT, padx=(0, 10))
        self.brand_text = tk.Label(
            brand, text="ZIPFOLDER\nREPAIR", justify=LEFT, anchor="w",
            bg=self.colors["sidebar"], fg=self.colors["text"],
            font=("Segoe UI", 10, "bold"),
        )
        self.brand_text.pack(side=LEFT)

        self.workspace_label = tk.Label(
            sidebar, text="WORKSPACE", bg=self.colors["sidebar"], fg=self.colors["muted"],
            font=("Segoe UI", 8, "bold"), anchor="w",
        )
        self.workspace_label.pack(fill=X, padx=20, pady=(0, 8))
        self.nav_buttons: dict[str, tk.Button] = {}
        self._navigation_specs = {
            "extract": ("⇧", "⇧   Giải nén ZIP"),
            "dashboard": ("◷", "◷   Tổng quan"),
            "mods": ("▤", "▤   Mods cục bộ"),
            "history": ("☷", "☷   Lịch sử hoạt động"),
        }
        for page_key, (icon, label) in self._navigation_specs.items():
            button = tk.Button(
                sidebar, text=label, anchor="w", padx=14, pady=11,
                bg=self.colors["sidebar"], fg=self.colors["muted"],
                activebackground=self.colors["selected"], activeforeground=self.colors["text"],
                relief="flat", borderwidth=0, highlightthickness=0,
                font=("Segoe UI", 10), cursor="hand2",
                command=lambda key=page_key: self._show_page(key),
            )
            button.pack(fill=X, padx=10, pady=2)
            self.nav_buttons[page_key] = button

        self.sidebar_separator = tk.Frame(sidebar, bg=self.colors["border"], height=1)
        self.sidebar_separator.pack(fill=X, padx=16, pady=18)
        self.sidebar_footer = tk.Label(
            sidebar, text="Local workspace", bg=self.colors["sidebar"], fg=self.colors["muted"],
            font=("Segoe UI", 9), anchor="w",
        )
        self.sidebar_footer.pack(side="bottom", fill=X, padx=20, pady=(0, 20))
        self.exit_button = tk.Button(
            sidebar, text="Thoát", anchor="w", padx=14, pady=9,
            bg=self.colors["sidebar"], fg=self.colors["muted"],
            activebackground=self.colors["selected"], activeforeground=self.colors["text"],
            relief="flat", borderwidth=0, highlightthickness=0,
            font=("Segoe UI", 9), cursor="hand2", command=self._on_close,
        )
        self.exit_button.pack(side="bottom", fill=X, padx=10, pady=(0, 8))

        header = tk.Frame(main, bg=self.colors["app"])
        self.main_header = header
        header.pack(fill=X, padx=30, pady=(24, 14))
        self.page_title = tk.Label(
            header, text="", bg=self.colors["app"], fg=self.colors["text"],
            font=("Segoe UI", 20, "bold"), anchor="w",
        )
        self.page_title.pack(anchor="w")
        self.page_subtitle = tk.Label(
            header, text="", bg=self.colors["app"], fg=self.colors["muted"],
            font=("Segoe UI", 10), anchor="w",
        )
        self.page_subtitle.pack(anchor="w", pady=(4, 0))

        self.page_host = ttk.Frame(main, style="App.TFrame")
        self.page_host.pack(fill=BOTH, expand=True, padx=30, pady=(0, 24))
        self.pages: dict[str, ttk.Frame] = {}
        for page_key in ("extract", "dashboard", "mods", "history"):
            self.pages[page_key] = ttk.Frame(
                self.page_host, style="App.TFrame", padding=(0, 4, 0, 0)
            )

        outer = self.pages["extract"]
        dashboard_tab = self.pages["dashboard"]
        local_mods_tab = self.pages["mods"]
        history_tab = self.pages["history"]

        zip_panel = RoundedPanel(
            outer, app_background=self.colors["app"], surface=self.colors["surface"],
            border=self.colors["border"], radius=14,
        )
        zip_panel.pack(fill=X, pady=(0, 12))
        zip_frame = zip_panel.content
        ttk.Label(zip_frame, text="Tệp ZIP", style="Card.TLabel", font=("Segoe UI", 11, "bold")).pack(anchor="w")
        ttk.Label(
            zip_frame,
            text="Chọn một hoặc nhiều gói mod. ZIP dạng xxxxx.zip, xxxxx (1).zip, … "
                 "sẽ được ghép theo thứ tự vào cùng một mod; cần chọn đủ các phần.",
            style="Card.TLabel", wraplength=850, justify="left",
        ).pack(anchor="w", pady=(2, 8))
        list_frame = ttk.Frame(zip_frame, style="Card.TFrame")
        list_frame.pack(fill=X, pady=(0, 8))
        self.archive_listbox = tk.Listbox(
            list_frame, height=5, selectmode=tk.EXTENDED, exportselection=False,
            bg=self.colors["surface"], fg=self.colors["text"],
            selectbackground=self.colors["accent_soft"], selectforeground=self.colors["text"],
            relief="flat", borderwidth=0, highlightthickness=1,
            highlightbackground=self.colors["border"], activestyle="none",
            font=("Segoe UI", 9),
        )
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.archive_listbox.yview)
        self.archive_listbox.configure(yscrollcommand=scrollbar.set)
        self.archive_listbox.pack(side=LEFT, fill=X, expand=True)
        scrollbar.pack(side="right", fill="y")
        self._refresh_archive_listbox()

        zip_buttons = ttk.Frame(zip_frame, style="Card.TFrame")
        zip_buttons.pack(fill=X)
        RoundedButton(
            zip_buttons, "Chọn ZIP", self._browse_archives, width=104,
            canvas_background=self.colors["surface"], background=self.colors["accent"],
            foreground="#FFFFFF", border=self.colors["accent"],
            hover_background=self.colors["accent_hover"], bold=True,
        ).pack(side=LEFT)
        RoundedButton(
            zip_buttons, "Bỏ mục chọn", self._remove_selected_archives, width=116,
            canvas_background=self.colors["surface"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=LEFT, padx=(8, 0))
        RoundedButton(
            zip_buttons, "Xóa tất cả", self._clear_archives, width=96,
            canvas_background=self.colors["surface"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=LEFT, padx=(8, 0))

        path_panel = RoundedPanel(
            outer, app_background=self.colors["app"], surface=self.colors["surface"],
            border=self.colors["border"], radius=14,
        )
        path_panel.pack(fill=X, pady=(0, 2))
        self._path_row(
            path_panel.content, "Thư mục Mods", self.destination_var, self._browse_destination
        )
        name_panel = RoundedPanel(
            outer, app_background=self.colors["app"], surface=self.colors["surface"],
            border=self.colors["border"], radius=14,
        )
        name_panel.pack(fill=X, pady=(10, 0))
        name_options = name_panel.content
        ttk.Label(name_options, text="Đặt tên folder", style="Card.TLabel", font=("Segoe UI", 11, "bold")).pack(
            anchor="w", pady=(0, 10)
        )
        self.name_mode_buttons: dict[str, dict[str, object]] = {}
        mode_specs = (
            ("smart", "Tự động", "Steam ID → manifest → tên ZIP."),
            ("steam", "Steam Workshop", "Tra ID, kèm số ID vào tên."),
            ("manifest", "Manifest", "Dùng Name trong manifest.xml."),
            ("archive", "Tên file ZIP", "Dùng nguyên tên ZIP."),
        )
        mode_row = ttk.Frame(name_options, style="Card.TFrame")
        mode_row.pack(fill=X, pady=(0, 10))
        self.mode_row = mode_row
        self._mode_grid_columns = None
        for index, (mode, title, detail) in enumerate(mode_specs):
            mode_row.columnconfigure(index, weight=1, uniform="name-mode")
            panel = RoundedPanel(
                mode_row, app_background=self.colors["surface"],
                surface=self.colors["surface"], border=self.colors["border"], radius=10,
            )
            panel.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 8, 0))
            title_label = tk.Label(
                panel.content, text=title, anchor="w", bg=self.colors["surface"],
                fg=self.colors["text"], font=("Segoe UI", 9, "bold"), cursor="hand2",
            )
            title_label.pack(fill=X)
            detail_label = tk.Label(
                panel.content, text=detail, anchor="w", justify=LEFT,
                wraplength=190, bg=self.colors["surface"], fg=self.colors["muted"],
                font=("Segoe UI", 8), cursor="hand2",
            )
            detail_label.pack(fill=X, pady=(4, 0))
            self.name_mode_buttons[mode] = {
                "panel": panel, "title": title_label, "detail": detail_label,
            }
            for widget in (panel, panel.content, title_label, detail_label):
                widget.bind(
                    "<Button-1>",
                    lambda _event, selected=mode: self._select_folder_name_mode(selected),
                )
        mode_row.bind("<Configure>", self._on_name_mode_resize)
        self._layout_name_mode_cards(900)
        toggle_row = tk.Frame(name_options, bg=self.colors["surface"])
        toggle_row.pack(fill=X)
        self.rename_zip_toggle = tk.Canvas(
            toggle_row, width=42, height=24, bg=self.colors["surface"],
            highlightthickness=0, cursor="hand2",
        )
        self.rename_zip_toggle.pack(side=LEFT, padx=(0, 8))
        self.rename_zip_toggle_label = tk.Label(
            toggle_row, text="Đổi tên file ZIP theo tên đã chọn", anchor="w",
            bg=self.colors["surface"], fg=self.colors["text"],
            font=("Segoe UI", 9), cursor="hand2",
        )
        self.rename_zip_toggle_label.pack(side=LEFT)
        self.rename_zip_toggle.bind("<Button-1>", lambda _event: self._toggle_rename_zip())
        self.rename_zip_toggle_label.bind("<Button-1>", lambda _event: self._toggle_rename_zip())

        self.status_panel = RoundedPanel(
            outer, app_background=self.colors["app"], surface=self.colors["surface"],
            border=self.colors["border"], radius=12,
        )
        self.status_panel.pack(fill=X, pady=(14, 0))
        status_card = self.status_panel.content
        self.progress = ttk.Progressbar(
            status_card, variable=self.progress_var, maximum=100, mode="determinate"
        )
        self.progress.pack(fill=X, pady=(0, 8))
        self.status_label = tk.Label(
            status_card, textvariable=self.status_var, bg=self.colors["surface"],
            fg=self.colors["muted"], font=("Segoe UI", 9), anchor="w",
        )
        self.status_label.pack(fill=X)

        actions = ttk.Frame(outer, style="App.TFrame")
        actions.pack(fill=X, pady=(14, 0))
        self.extract_button = RoundedButton(
            actions, "Giải nén ZIP", self._start_extraction, width=148, height=42,
            canvas_background=self.colors["app"], background=self.colors["accent"],
            foreground="#FFFFFF", border=self.colors["accent"],
            hover_background=self.colors["accent_hover"], bold=True,
        )
        self.extract_button.pack(side=LEFT)
        self._build_dashboard(dashboard_tab)
        self._build_local_mods_ui(local_mods_tab)
        self._build_history_ui(history_tab)
        self._refresh_dashboard(force=True)
        self._update_rename_zip_state()
        if self.current_mods_root and self.current_mods_root.is_dir():
            self._scan_local_mods()
        self._last_compact_layout = None
        self.root.bind("<Configure>", self._on_window_resize, add="+")
        self._show_page("extract")

    def _on_window_resize(self, event) -> None:
        if event.widget is not self.root or event.width <= 0:
            return
        compact = event.width < 1160
        if compact == self._last_compact_layout:
            return
        self._last_compact_layout = compact
        self.sidebar.configure(width=66 if compact else 220)
        if compact:
            self.brand.pack_configure(padx=8, pady=(14, 18))
            self.brand_text.pack_forget()
            self.brand_mark.pack_forget()
            self.brand_mark.pack(anchor="center")
            self.workspace_label.configure(text="MENU", anchor="center")
            self.workspace_label.pack_configure(padx=0, pady=(0, 8))
            self.sidebar_separator.pack_configure(padx=8, pady=12)
            self.sidebar_footer.configure(text="●", anchor="center")
            self.sidebar_footer.pack_configure(padx=0, pady=(0, 14))
            self.exit_button.configure(text="×", anchor="center", padx=0)
            self.exit_button.pack_configure(padx=5, pady=(0, 8))
            for key, button in self.nav_buttons.items():
                icon, _label = self._navigation_specs[key]
                button.configure(text=icon, anchor="center", padx=0)
                button.pack_configure(padx=5, pady=4)
        else:
            self.brand.pack_configure(padx=18, pady=(24, 28))
            self.brand_mark.pack_forget()
            self.brand_mark.pack(side=LEFT, padx=(0, 10))
            self.brand_text.pack_forget()
            self.brand_text.pack(side=LEFT)
            self.workspace_label.configure(text="WORKSPACE", anchor="w")
            self.workspace_label.pack_configure(padx=20, pady=(0, 8))
            self.sidebar_separator.pack_configure(padx=16, pady=18)
            self.sidebar_footer.configure(text="Local workspace", anchor="w")
            self.sidebar_footer.pack_configure(padx=20, pady=(0, 20))
            self.exit_button.configure(text="Thoát", anchor="w", padx=14)
            self.exit_button.pack_configure(padx=10, pady=(0, 8))
            for key, button in self.nav_buttons.items():
                _icon, label = self._navigation_specs[key]
                button.configure(text=label, anchor="w", padx=14)
                button.pack_configure(padx=10, pady=2)
        self.main_header.pack_configure(
            padx=18 if compact else 30,
            pady=(18, 12) if compact else (24, 14),
        )
        self.page_host.pack_configure(
            padx=16 if compact else 30,
            pady=(0, 18) if compact else (0, 24),
        )

    def _show_page(self, page_key: str) -> None:
        page_data = {
            "extract": ("Giải nén ZIP", "Giải nén và sắp xếp mod vào thư mục Mods."),
            "dashboard": ("Tổng quan", "Theo dõi các mod đã xử lý và version."),
            "mods": ("Mods cục bộ", "Xem mod đã cài và thông tin trong manifest."),
            "history": ("Lịch sử hoạt động", "Tìm kiếm toàn bộ các lần xử lý ZIP đã ghi log."),
        }
        for frame in self.pages.values():
            frame.pack_forget()
        self.pages[page_key].pack(fill=BOTH, expand=True)
        title, subtitle = page_data[page_key]
        self.page_title.configure(text=title)
        self.page_subtitle.configure(text=subtitle)
        for key, button in self.nav_buttons.items():
            active = key == page_key
            button.configure(
                bg=self.colors["surface"] if active else self.colors["sidebar"],
                fg=self.colors["accent"] if active else self.colors["muted"],
                font=("Segoe UI", 10, "bold" if active else "normal"),
            )

    def _on_name_mode_resize(self, event) -> None:
        self._layout_name_mode_cards(event.width)

    def _layout_name_mode_cards(self, width: int) -> None:
        columns = 4 if width >= 780 else 2
        specs = list(self.name_mode_buttons.items())
        for column in range(4):
            if column < columns:
                self.mode_row.columnconfigure(column, weight=1, uniform="name-mode")
            else:
                self.mode_row.columnconfigure(column, weight=0)
        for index, (_mode, widgets) in enumerate(specs):
            panel = widgets["panel"]
            target_row, target_column = divmod(index, columns)
            if self._mode_grid_columns != columns:
                panel.grid_configure(row=target_row, column=target_column)
            widgets["detail"].configure(
                wraplength=max(125, width // columns - 48)
            )
        self._mode_grid_columns = columns

    def _refresh_name_mode_cards(self) -> None:
        for mode, widgets in self.name_mode_buttons.items():
            selected = self.folder_name_mode_var.get() == mode
            surface = self.colors["accent_soft"] if selected else self.colors["surface"]
            border = self.colors["accent"] if selected else self.colors["border"]
            widgets["panel"].set_colors(surface, border)
            widgets["title"].configure(
                bg=surface, fg=self.colors["accent"] if selected else self.colors["text"]
            )
            widgets["detail"].configure(bg=surface)

    def _select_folder_name_mode(self, mode: str) -> None:
        self.folder_name_mode_var.set(mode)
        self._update_rename_zip_state()
        self._queue_config_save()

    def _toggle_rename_zip(self) -> None:
        if self.folder_name_mode_var.get() not in {"smart", "steam", "manifest"}:
            return
        self.rename_zip_var.set(not self.rename_zip_var.get())
        self._draw_rename_zip_toggle()
        self._queue_config_save()

    def _draw_rename_zip_toggle(self) -> None:
        canvas = self.rename_zip_toggle
        canvas.delete("all")
        enabled = self.folder_name_mode_var.get() in {"smart", "steam", "manifest"}
        active = enabled and self.rename_zip_var.get()
        color = self.colors["accent"] if active else self.colors["border"]
        if not enabled:
            color = self.colors["selected"]
        canvas.create_oval(2, 3, 20, 21, fill=color, outline=color)
        canvas.create_rectangle(11, 3, 31, 21, fill=color, outline=color)
        canvas.create_oval(22, 3, 40, 21, fill=color, outline=color)
        knob_x = 23 if active else 3
        canvas.create_oval(knob_x, 4, knob_x + 16, 20, fill="#FFFFFF", outline="#FFFFFF")
        self.rename_zip_toggle_label.configure(
            fg=self.colors["muted"] if not enabled else self.colors["text"]
        )
        canvas.configure(cursor="hand2" if enabled else "arrow")
        self.rename_zip_toggle_label.configure(cursor="hand2" if enabled else "arrow")

    def _update_rename_zip_state(self) -> None:
        supports_rename = self.folder_name_mode_var.get() in {"smart", "steam", "manifest"}
        if not supports_rename:
            self.rename_zip_var.set(False)
        if hasattr(self, "name_mode_buttons"):
            self._refresh_name_mode_cards()
        if hasattr(self, "rename_zip_toggle"):
            self._draw_rename_zip_toggle()

    def _make_table_toolbar(self, parent, table_key: str, label: str) -> None:
        toolbar = tk.Frame(parent, bg=self.colors["app"])
        toolbar.pack(fill=X, pady=(0, 8))
        search_var = tk.StringVar(value="")
        latin_var = tk.BooleanVar(value=False)
        count_var = tk.StringVar(value="0 mục")
        self._table_search_vars[table_key] = search_var
        self._table_latin_vars[table_key] = latin_var
        self._table_count_vars[table_key] = count_var
        ttk.Entry(toolbar, textvariable=search_var, width=28).pack(side=LEFT, fill=X, expand=True)
        ttk.Label(toolbar, text=f"  {label}", style="Muted.TLabel").pack(side=LEFT)
        tk.Checkbutton(
            toolbar, text="Lọc Latin", variable=latin_var,
            command=lambda key=table_key: self._apply_table_filter(key),
            bg=self.colors["app"], fg=self.colors["muted"],
            activebackground=self.colors["app"], activeforeground=self.colors["text"],
            selectcolor=self.colors["surface"], font=("Segoe UI", 9),
            relief="flat", borderwidth=0,
        ).pack(side=LEFT, padx=(10, 4))
        RoundedButton(
            toolbar, "Cột hiển thị", lambda key=table_key: self._open_column_picker(key),
            width=104, canvas_background=self.colors["app"],
            background=self.colors["surface"], foreground=self.colors["text"],
            border=self.colors["border"], hover_background=self.colors["selected"],
        ).pack(side=LEFT, padx=(4, 10))
        ttk.Label(toolbar, textvariable=count_var, style="Muted.TLabel").pack(side=RIGHT)
        search_var.trace_add(
            "write", lambda *_args, key=table_key: self._apply_table_filter(key)
        )

    def _register_table(self, tree, table_key: str, specs: tuple) -> None:
        columns = tuple(item[0] for item in specs)
        saved = self._visible_columns_config.get(table_key)
        if not isinstance(saved, list):
            saved = list(columns)
        visible = set(column for column in saved if column in columns) or {columns[0]}
        variables = {
            column: tk.BooleanVar(value=column in visible) for column in columns
        }
        self._table_column_vars[table_key] = variables
        self._table_trees[table_key] = tree
        self._table_rows[table_key] = []
        tree.configure(displaycolumns=tuple(column for column in columns if column in visible))

    def _open_column_picker(self, table_key: str) -> None:
        tree = self._table_trees.get(table_key)
        if tree is None:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("Cột hiển thị")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.configure(bg=self.colors["surface"])
        panel = RoundedPanel(
            dialog, app_background=self.colors["app"], surface=self.colors["surface"],
            border=self.colors["border"], radius=14,
        )
        panel.pack(fill=BOTH, expand=True, padx=10, pady=10)
        ttk.Label(
            panel.content, text="Chọn các cột cần xem", style="Card.TLabel",
            font=("Segoe UI", 10, "bold"),
        ).pack(anchor="w", pady=(0, 7))
        variables = self._table_column_vars[table_key]
        for column, variable in variables.items():
            label = self._tree_heading_texts.get(tree, {}).get(column, column)
            tk.Checkbutton(
                panel.content, text=label, variable=variable,
                command=lambda key=table_key: self._apply_column_visibility(key),
                anchor="w", bg=self.colors["surface"], fg=self.colors["text"],
                activebackground=self.colors["surface"], selectcolor=self.colors["accent_soft"],
                font=("Segoe UI", 9), relief="flat", borderwidth=0,
            ).pack(fill=X, pady=1)
        RoundedButton(
            panel.content, "Đóng", dialog.destroy, width=76,
            canvas_background=self.colors["surface"], background=self.colors["accent"],
            foreground="#FFFFFF", border=self.colors["accent"],
            hover_background=self.colors["accent_hover"], bold=True,
        ).pack(anchor="e", pady=(8, 0))
        dialog.grab_set()

    def _apply_column_visibility(self, table_key: str) -> None:
        variables = self._table_column_vars.get(table_key, {})
        visible = [column for column, variable in variables.items() if variable.get()]
        if not visible and variables:
            first_column = next(iter(variables))
            variables[first_column].set(True)
            visible = [first_column]
        tree = self._table_trees.get(table_key)
        if tree is not None:
            tree.configure(displaycolumns=tuple(visible))
        self._queue_config_save()

    def _apply_table_filter(self, table_key: str) -> None:
        tree = self._table_trees.get(table_key)
        if tree is None:
            return
        raw_query = self._table_search_vars[table_key].get().strip()
        query = raw_query.casefold()
        use_latin = self._table_latin_vars[table_key].get()
        if use_latin:
            query = filter_latin_text(query).casefold()
        query_removed_entirely = bool(raw_query and use_latin and not query)
        for item in tree.get_children(""):
            tree.delete(item)
        visible_count = 0
        for row_data in self._table_rows.get(table_key, []):
            values, tag, searchable = row_data[:3]
            has_manifest_name = bool(row_data[3]) if len(row_data) > 3 else False
            search_text = filter_latin_text(searchable) if use_latin else searchable
            if query_removed_entirely or (query and query not in search_text.casefold()):
                continue
            display_values = values
            if use_latin and table_key == "dashboard":
                display_values = (
                    *values[:2], display_mod_name(values[2], filter_latin=True), *values[3:]
                )
            elif use_latin and table_key == "local" and has_manifest_name:
                display_values = (
                    values[0], display_mod_name(values[1], filter_latin=True), *values[2:]
                )
            tree.insert("", END, values=display_values, tags=(tag,) if tag else ())
            visible_count += 1
        total = len(self._table_rows.get(table_key, []))
        self._table_count_vars[table_key].set(
            f"{visible_count}/{total} mục" if query else f"{total} mục"
        )
        self._reapply_tree_sort(tree)
        self._renumber_tree(tree)

    def _renumber_tree(self, tree) -> None:
        if "stt" not in tree["columns"]:
            return
        for index, item in enumerate(tree.get_children(""), start=1):
            tree.set(item, "stt", str(index))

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
            suffix = (" ↓" if reverse else " ↑") if key == column else ""
            tree.heading(key, text=f"{label}{suffix}")
        self._sort_treeview(tree, column, reverse)

    def _sort_treeview(self, tree, column: str, reverse: bool = False) -> None:
        unknown_values = {"", "unknown", "none", "n/a", "-"}
        known_items = []
        unknown_items = []
        table_key = next((key for key, value in self._table_trees.items() if value is tree), None)
        latin_only = bool(table_key and self._table_latin_vars[table_key].get())
        for item in tree.get_children(""):
            value = str(tree.set(item, column) or "").strip()
            if value.casefold() in unknown_values:
                unknown_items.append(item)
            else:
                known_items.append(item)
        known_items.sort(
            key=lambda item: sortable_column_key(
                tree.set(item, column), column, latin_only=latin_only
            ),
            reverse=reverse,
        )
        for index, item in enumerate(known_items + unknown_items):
            tree.move(item, "", index)
        self._renumber_tree(tree)

    def _reapply_tree_sort(self, tree) -> None:
        state = self._tree_sort_state.get(tree)
        if state:
            self._sort_treeview(tree, state[0], state[1])

    def _build_dashboard(self, parent) -> None:
        columns = (
            ("stt", "STT", 55), ("record_id", "Log ID", 95), ("name", "Mod", 220),
            ("author", "Author", 120), ("steam_item_id", "Workshop ID", 105),
            ("manifest_mod_id", "Manifest ID", 120),
            ("last_downloaded_at", "Last downloaded", 175),
            ("current_version", "Current", 100), ("old_version", "Old", 90),
            ("version_status", "Status", 130), ("steam_updated_at", "Steam Workshop updated", 180),
        )
        toolbar = ttk.Frame(parent, style="App.TFrame")
        toolbar.pack(fill=X, pady=(0, 4))
        ttk.Label(
            toolbar, text="Current là bản vừa tải · Old là bản cài trước đó.",
            style="Muted.TLabel",
        ).pack(side=LEFT)
        RoundedButton(
            toolbar, "Làm mới", lambda: self._refresh_dashboard(force=True), width=90,
            canvas_background=self.colors["app"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=RIGHT)
        self._make_table_toolbar(parent, "dashboard", "tìm trong Tổng quan")
        table_frame = ttk.Frame(parent)
        table_frame.pack(fill=BOTH, expand=True)
        self.dashboard_tree = ttk.Treeview(
            table_frame, columns=tuple(item[0] for item in columns), show="headings", height=20
        )
        for key, title, width in columns:
            self.dashboard_tree.heading(key, text=title)
            self.dashboard_tree.column(
                key, width=width, minwidth=45 if key == "stt" else 75, stretch=False
            )
        self._register_table(self.dashboard_tree, "dashboard", columns)
        self._make_tree_sortable(
            self.dashboard_tree, tuple(item[0] for item in columns if item[0] != "stt")
        )
        tree_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.dashboard_tree.yview)
        tree_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.dashboard_tree.xview)
        self.dashboard_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.dashboard_tree.grid(row=0, column=0, sticky="nsew")
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.dashboard_tree.tag_configure(
            "unknown", foreground="#80621D", background="#F6F2E8"
        )
        self.dashboard_tree.tag_configure(
            "updated", foreground="#A3342C", background="#FBE8E6"
        )
        self.dashboard_tree.tag_configure(
            "current", foreground="#17633F", background="#EAF5EE"
        )
        self.dashboard_tree.tag_configure(
            "downgraded", foreground="#8A5B13", background="#FFF3DE"
        )
        self.dashboard_status_var = tk.StringVar(value=f"Log: {self.log_path}")
        ttk.Label(parent, textvariable=self.dashboard_status_var, wraplength=940).pack(
            anchor="w", pady=(6, 0)
        )

    def _build_history_ui(self, parent) -> None:
        columns = (
            ("stt", "STT", 55), ("last_downloaded_at", "Thời gian", 175), ("name", "Mod", 210),
            ("author", "Author", 120), ("steam_item_id", "Workshop ID", 105),
            ("manifest_mod_id", "Manifest ID", 120), ("current_version", "Current", 95),
            ("old_version", "Old", 85), ("version_status", "Status", 120),
            ("steam_updated_at", "Steam updated", 175), ("archive_path", "ZIP nguồn", 180),
            ("mod_folder", "Thư mục mod", 180), ("manifest_path", "Manifest", 150),
            ("manifest_error", "Lỗi manifest", 220), ("steam_lookup_error", "Lỗi Steam", 220),
        )
        self._make_table_toolbar(parent, "history", "tìm toàn bộ lịch sử")
        table_frame = ttk.Frame(parent)
        table_frame.pack(fill=BOTH, expand=True)
        self.history_tree = ttk.Treeview(
            table_frame, columns=tuple(item[0] for item in columns), show="headings", height=22
        )
        for key, title, width in columns:
            self.history_tree.heading(key, text=title)
            self.history_tree.column(
                key, width=width, minwidth=45 if key == "stt" else 80, stretch=False
            )
        self._register_table(self.history_tree, "history", columns)
        self._make_tree_sortable(
            self.history_tree, tuple(item[0] for item in columns if item[0] != "stt")
        )
        tree_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.history_tree.yview)
        tree_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.history_tree.xview)
        self.history_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.history_tree.grid(row=0, column=0, sticky="nsew")
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.history_tree.tag_configure(
            "unknown", foreground="#80621D", background="#F6F2E8"
        )
        self.history_tree.tag_configure(
            "updated", foreground="#A3342C", background="#FBE8E6"
        )
        self.history_tree.tag_configure(
            "current", foreground="#17633F", background="#EAF5EE"
        )
        self.history_tree.tag_configure(
            "downgraded", foreground="#8A5B13", background="#FFF3DE"
        )
        self.history_status_var = tk.StringVar(value=f"Log: {self.log_path}")
        ttk.Label(parent, textvariable=self.history_status_var, wraplength=940).pack(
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
            for record in records:
                for field_name in ("archive_path", "mod_folder", "manifest_path"):
                    value = record.get(field_name)
                    if isinstance(value, str) and value:
                        record[field_name] = value.replace("\\", "/").rsplit("/", 1)[-1]
        except OSError as exc:
            records = []
            self.dashboard_status_var.set(f"Không đọc được log {self.log_path}: {exc}")

        latest_by_mod: dict[str, dict] = {}
        for record in records:
            key = (
                record.get("steam_item_id") or record.get("manifest_mod_id")
                or record.get("name") or record.get("record_id")
            )
            latest_by_mod[str(key)] = record
        latest_rows = sorted(
            latest_by_mod.values(),
            key=lambda record: record.get("last_downloaded_at") or "",
            reverse=True,
        )
        self._table_rows["dashboard"] = [
            ((
                "", record.get("record_id") or "Unknown", record.get("name") or "Unknown",
                record.get("author") or "Unknown", record.get("steam_item_id") or "Unknown",
                record.get("manifest_mod_id") or "Unknown",
                format_local_datetime(record.get("last_downloaded_at")),
                record.get("current_version") or "Unknown", record.get("old_version") or "Unknown",
                record.get("version_status") or "Unknown",
                format_local_datetime(record.get("steam_updated_at")),
            ), record.get("version_status") or "Unknown", " ".join(str(value or "") for value in record.values()))
            for record in latest_rows
        ]
        self._table_rows["history"] = []
        for record in reversed(records):
            status = record.get("version_status") or "Unknown"
            values = (
                "", format_local_datetime(record.get("last_downloaded_at")),
                record.get("name") or "Unknown", record.get("author") or "Unknown",
                record.get("steam_item_id") or "Unknown", record.get("manifest_mod_id") or "Unknown",
                record.get("current_version") or "Unknown", record.get("old_version") or "Unknown",
                status, format_local_datetime(record.get("steam_updated_at")),
                record.get("archive_path") or "", record.get("mod_folder") or "",
                record.get("manifest_path") or "", record.get("manifest_error") or "",
                record.get("steam_lookup_error") or "",
            )
            self._table_rows["history"].append(
                (values, status, " ".join(str(value or "") for value in record.values()))
            )
        self._apply_table_filter("dashboard")
        self._apply_table_filter("history")
        self.dashboard_status_var.set(
            f"{len(latest_rows)} mod • {len(records)} log entries • {self.log_path}"
        )
        self.history_status_var.set(f"{len(records)} bản ghi • {self.log_path}")

    def _build_local_mods_ui(self, parent) -> None:
        root_row = ttk.Frame(parent, style="App.TFrame")
        root_row.pack(fill=X, pady=(0, 8))
        ttk.Label(root_row, text="Thư mục Mods", width=18).pack(side=LEFT)
        ttk.Entry(root_row, textvariable=self.mods_root_var).pack(
            side=LEFT, fill=X, expand=True, padx=(0, 8)
        )
        RoundedButton(
            root_row, "Duyệt", self._browse_local_mods_root, width=82,
            canvas_background=self.colors["app"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=LEFT)
        RoundedButton(
            root_row, "Quét lại", self._scan_local_mods, width=92,
            canvas_background=self.colors["app"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=LEFT, padx=(8, 0))

        columns = (
            ("stt", "STT", 55), ("mod_name", "Tên mod (manifest)", 260),
            ("folder_name", "Tên thư mục", 220),
            ("manifest_id", "Manifest ID", 150), ("author", "Author", 180),
            ("mod_version", "ModVersion", 120), ("folder_path", "Đường dẫn", 250),
        )
        self._make_table_toolbar(parent, "local", "tìm trong Mods cục bộ")
        table_frame = ttk.Frame(parent)
        table_frame.pack(fill=BOTH, expand=True)
        self.local_mod_tree = ttk.Treeview(
            table_frame, columns=tuple(item[0] for item in columns), show="headings", height=20
        )
        for key, title, width in columns:
            self.local_mod_tree.heading(key, text=title)
            self.local_mod_tree.column(
                key, width=width, minwidth=45 if key == "stt" else 80, stretch=False
            )
        self._register_table(self.local_mod_tree, "local", columns)
        self._make_tree_sortable(
            self.local_mod_tree, tuple(item[0] for item in columns if item[0] != "stt")
        )
        tree_y = ttk.Scrollbar(table_frame, orient="vertical", command=self.local_mod_tree.yview)
        tree_x = ttk.Scrollbar(table_frame, orient="horizontal", command=self.local_mod_tree.xview)
        self.local_mod_tree.configure(yscrollcommand=tree_y.set, xscrollcommand=tree_x.set)
        self.local_mod_tree.grid(row=0, column=0, sticky="nsew")
        tree_y.grid(row=0, column=1, sticky="ns")
        tree_x.grid(row=1, column=0, sticky="ew")
        table_frame.rowconfigure(0, weight=1)
        table_frame.columnconfigure(0, weight=1)
        self.local_mod_tree.tag_configure(
            "missing", foreground="#80621D", background="#F6F2E8"
        )
        self.local_mod_tree.tag_configure(
            "error", foreground="#A3342C", background="#FBE8E6"
        )
        self.local_mod_tree.tag_configure(
            "name-conflict", foreground="#805B22", background="#FFF4E3"
        )
        self.local_mod_tree.tag_configure(
            "duplicate", foreground="#8A3D62", background="#F8EAF1"
        )
        ttk.Label(parent, textvariable=self.local_mod_status_var, wraplength=940).pack(
            anchor="w", pady=(6, 0)
        )
        self.local_duplicate_warning_label = tk.Label(
            parent, textvariable=self.local_duplicate_warning_var, anchor="w",
            justify=LEFT, wraplength=940, bg=self.colors["app"],
            fg="#8A3D62", font=("Segoe UI", 9, "bold"),
        )
        self.local_duplicate_warning_label.pack(anchor="w", fill=X, pady=(4, 0))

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
        try:
            rows = scan_local_mod_directories(root)
        except OSError as exc:
            messagebox.showerror(
                "Không thể quét Mods", f"Không đọc được thư mục {root}: {exc}", parent=self.root
            )
            return
        table_rows = []
        for row in rows:
            status = row["manifest_status"]
            if row.get("duplicate_warning"):
                tag = "duplicate"
            elif status.startswith("Không có"):
                tag = "missing"
            elif status.startswith("Lỗi"):
                tag = "error"
            elif "ưu tiên" in status:
                tag = "name-conflict"
            else:
                tag = ""
            values = (
                "", row["mod_name"], row["folder_name"], row.get("manifest_id") or "Unknown",
                row.get("author") or "Unknown", row.get("mod_version") or "Unknown",
                row.get("folder_path") or "",
            )
            table_rows.append((
                values, tag, " ".join(str(value or "") for value in row.values()),
                row.get("has_manifest_name", False),
            ))
        self._table_rows["local"] = table_rows
        self._apply_table_filter("local")
        manifest_count = sum(1 for row in rows if row["has_manifest"])
        duplicate_warnings = list(dict.fromkeys(
            row["duplicate_warning"] for row in rows if row.get("duplicate_warning")
        ))
        self.local_mod_status_var.set(
            f"Đã quét {len(rows)} folder trong {root} • {manifest_count} có manifest.xml"
        )
        if duplicate_warnings:
            self.local_duplicate_warning_var.set(
                "⚠ Phát hiện mod trùng lặp có nhiều version:\n"
                + "\n".join(duplicate_warnings)
            )
        else:
            self.local_duplicate_warning_var.set("")

    def _schedule_dashboard_refresh(self) -> None:
        self._refresh_dashboard()
        self.root.after(1500, self._schedule_dashboard_refresh)

    def _path_row(self, parent, label: str, variable: tk.StringVar, browse_command) -> None:
        row = ttk.Frame(parent, style="Card.TFrame")
        row.pack(fill=X, pady=4)
        ttk.Label(row, text=label, width=16, style="Card.TLabel").pack(side=LEFT)
        ttk.Entry(row, textvariable=variable).pack(side=LEFT, fill=X, expand=True, padx=(0, 8))
        RoundedButton(
            row, "Duyệt", browse_command, width=82,
            canvas_background=self.colors["surface"], background=self.colors["surface"],
            foreground=self.colors["text"], border=self.colors["border"],
            hover_background=self.colors["selected"],
        ).pack(side=LEFT)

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
        self._queue_config_save()

    def _apply_archive_rename(self, old_path: str, new_path: str) -> None:
        old_key = os.path.normcase(os.path.abspath(old_path))
        new_archive = Path(new_path)
        self.archive_paths = [
            new_archive if os.path.normcase(os.path.abspath(path)) == old_key else path
            for path in self.archive_paths
        ]
        self._refresh_archive_listbox()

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
        rename_archives = self.rename_zip_var.get() and name_mode in {"smart", "steam", "manifest"}
        try:
            archive_groups = group_split_archives(archives)
        except ValueError as exc:
            messagebox.showerror("Thiếu phần ZIP", str(exc), parent=self.root)
            return
        if use_steam_title:
            invalid = [
                group[0].name for group in archive_groups
                if not re.fullmatch(r"\d+", group[0].stem)
            ]
            if invalid:
                messagebox.showerror(
                    "Không nhận diện được Workshop ID",
                    "Đặt tên folder theo Steam yêu cầu tên từng ZIP "
                    "là ID số, ví dụ 3830180473.zip. "
                    f"File không hợp lệ: {invalid[0]}",
                    parent=self.root,
                )
                return

        output_root = Path(destination_text).expanduser()
        self._set_current_mods_root(output_root)
        self.busy = True
        self.extract_button.set_enabled(False)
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
            use_smart_name = name_mode == "smart"

            def report(index: int, count: int, archive_name: str) -> None:
                self.events.put(("prepare_progress", index, count, archive_name))

            jobs = prepare_extraction_jobs(
                archives,
                output_root,
                use_steam_title,
                report,
                rename_archives=rename_archives,
                use_manifest_name=use_manifest_name,
                use_smart_name=use_smart_name,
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
                parts = job.archive_parts or [job.archive]
                display_archive_names = ", ".join(part.name for part in parts)
                self.events.put((
                    "batch_status", archive_index, len(jobs),
                    display_archive_names, job.destination.name,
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
                    files, size = extract_archive_group(
                        parts, job.destination, report
                    )
                except Exception as exc:
                    raise RuntimeError(
                        f"Lỗi ở ZIP part của {display_archive_names}: {exc}"
                    ) from exc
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
                        f"Đã giải nén {display_archive_names} nhưng không ghi được log: {exc}",
                    ))

                rename_targets = job.archive_rename_targets or [job.archive_rename_to]
                for part, rename_target in zip(parts, rename_targets):
                    if rename_target is None:
                        continue
                    try:
                        old_path = str(part)
                        new_path = str(rename_target)
                        rename_file_without_overwrite(part, rename_target)
                        renamed_archives.append((old_path, new_path))
                        self.events.put(("archive_renamed", old_path, new_path))
                    except OSError as exc:
                        self.events.put((
                            "warning",
                            f"Đã giải nén {part.name} nhưng không đổi được tên ZIP "
                            f"thành {rename_target.name}: {exc}",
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
                elif kind == "archive_renamed":
                    _, old_path, new_path = event
                    self._apply_archive_rename(old_path, new_path)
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
                    for old_path, new_path in renamed_archives:
                        self._apply_archive_rename(old_path, new_path)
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
                            f"{Path(old_path).name} → {Path(new_path).name}"
                            for old_path, new_path in renamed_archives[:8]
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
        self.extract_button.set_enabled(True)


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
