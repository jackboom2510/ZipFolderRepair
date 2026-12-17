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
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
try:
    import tkinter as tk
    from tkinter import BOTH, LEFT, X, filedialog, messagebox, ttk
except ImportError:  # Tkinter is optional on some Linux Python distributions.
    tk = None
    BOTH = LEFT = X = None
    filedialog = messagebox = ttk = None


@dataclass
class ZipMember:
    info: zipfile.ZipInfo
    parts: tuple[str, ...]
    is_directory: bool


def fetch_steam_workshop_title(workshop_id: str) -> str:
    """Fetch a public Workshop item's title using Steam's published-file API."""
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
            f"Không thể lấy tên mod từ Steam (ID {workshop_id}). "
            "Kiểm tra kết nối internet hoặc tắt tùy chọn này để dùng tên mặc định."
        ) from exc

    details = payload.get("response", {}).get("publishedfiledetails", [])
    if not details or details[0].get("result") != 1:
        raise RuntimeError(
            f"Steam không trả về mod hợp lệ cho Workshop ID {workshop_id}. "
            "Có thể mod không tồn tại hoặc không công khai."
        )
    title = str(details[0].get("title", "")).strip()
    if not title:
        raise RuntimeError(f"Steam không trả về tên cho Workshop ID {workshop_id}.")
    return title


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


class ZipExtractorApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("ZIP extractor — khôi phục folder 0 byte")
        self.root.minsize(690, 370)
        self.events: queue.Queue = queue.Queue()
        self.busy = False

        self.archive_var = tk.StringVar()
        self.destination_var = tk.StringVar()
        self.use_steam_title_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Chọn file ZIP để bắt đầu.")
        self.progress_var = tk.DoubleVar(value=0)

        self._build_ui()
        self.root.after(120, self._poll_events)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=18)
        outer.pack(fill=BOTH, expand=True)

        ttk.Label(
            outer,
            text="Giải nén ZIP có folder bị ghi thành file 0 byte",
            font=("TkDefaultFont", 14, "bold"),
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(
            outer,
            text=(
                "Công cụ sẽ suy ra folder từ đường dẫn các mục con (ví dụ Art/file.png), "
                "kiểm tra CRC rồi giải nén vào thư mục đích."
            ),
            wraplength=610,
        ).pack(anchor="w", pady=(0, 16))

        self._path_row(outer, "File ZIP", self.archive_var, self._browse_archive)
        self._path_row(outer, "Thư mục đích", self.destination_var, self._browse_destination)
        ttk.Checkbutton(
            outer,
            text="Đặt tên folder giải nén theo tên mod trên Steam Workshop",
            variable=self.use_steam_title_var,
        ).pack(anchor="w", pady=(8, 2))
        ttk.Label(
            outer,
            text=(
                "Bật tùy chọn này để lấy Workshop ID từ tên file ZIP dạng 123456789.zip "
                "và tra tên mod trên Steam. Cần kết nối internet; tên thư mục cuối cùng "
                "sẽ thay cho phần cuối của đường dẫn đích."
            ),
            wraplength=640,
        ).pack(anchor="w", padx=(4, 0))

        self.progress = ttk.Progressbar(outer, variable=self.progress_var, maximum=100, mode="determinate")
        self.progress.pack(fill=X, pady=(16, 6))
        ttk.Label(outer, textvariable=self.status_var).pack(anchor="w")

        bottom = ttk.Frame(outer)
        bottom.pack(fill=X, pady=(18, 0))
        self.extract_button = ttk.Button(bottom, text="Giải nén", command=self._start_extraction)
        self.extract_button.pack(side=LEFT)
        ttk.Button(bottom, text="Thoát", command=self.root.destroy).pack(side=LEFT, padx=(8, 0))

    @staticmethod
    def _path_row(parent, label: str, variable: tk.StringVar, browse_command) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=X, pady=5)
        ttk.Label(row, text=label, width=15).pack(side=LEFT)
        ttk.Entry(row, textvariable=variable).pack(side=LEFT, fill=X, expand=True, padx=(0, 8))
        ttk.Button(row, text="Duyệt…", command=browse_command).pack(side=LEFT)

    def _browse_archive(self) -> None:
        path = filedialog.askopenfilename(
            title="Chọn file ZIP",
            filetypes=(("ZIP archives", "*.zip"), ("All files", "*.*")),
        )
        if path:
            self.archive_var.set(path)
            archive = Path(path)
            self.destination_var.set(str(archive.with_name(f"{archive.stem}_extracted")))

    def _browse_destination(self) -> None:
        path = filedialog.askdirectory(title="Chọn thư mục đích", mustexist=False)
        if path:
            self.destination_var.set(path)

    def _start_extraction(self) -> None:
        if self.busy:
            return
        archive_text = self.archive_var.get().strip()
        destination_text = self.destination_var.get().strip()
        if not archive_text:
            messagebox.showerror("Thiếu file ZIP", "Hãy chọn một file ZIP tồn tại.", parent=self.root)
            return
        if not destination_text:
            messagebox.showerror("Thiếu thư mục đích", "Hãy chọn thư mục đích.", parent=self.root)
            return
        archive = Path(archive_text).expanduser()
        destination = Path(destination_text).expanduser()
        if not archive.is_file():
            messagebox.showerror("Thiếu file ZIP", "Hãy chọn một file ZIP tồn tại.", parent=self.root)
            return

        use_steam_title = self.use_steam_title_var.get()
        if use_steam_title and not re.fullmatch(r"\d+", archive.stem):
            messagebox.showerror(
                "Không nhận diện được Workshop ID",
                "Khi bật tùy chọn tên Steam, tên ZIP phải là Workshop ID dạng số, "
                "ví dụ 3830180473.zip.",
                parent=self.root,
            )
            return

        self.busy = True
        self.extract_button.configure(state="disabled")
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        if use_steam_title:
            self.status_var.set(f"Đang lấy tên mod từ Steam (ID {archive.stem})…")
            worker = threading.Thread(
                target=self._resolve_steam_destination,
                args=(archive, destination, archive.stem),
                daemon=True,
            )
            worker.start()
            return

        if not self._confirm_overwrite(destination):
            self._finish()
            return
        self._launch_extraction(archive, destination)

    def _confirm_overwrite(self, destination: Path) -> bool:
        if destination.exists() and destination.is_dir() and any(destination.iterdir()):
            return messagebox.askyesno(
                "Thư mục không rỗng",
                "Thư mục đích đã có nội dung. File cùng tên có thể bị ghi đè. Tiếp tục?",
                parent=self.root,
            )
        return True

    def _resolve_steam_destination(
        self, archive: Path, destination: Path, workshop_id: str
    ) -> None:
        try:
            title = fetch_steam_workshop_title(workshop_id)
            folder_name = safe_folder_name(title, workshop_id)
            resolved_destination = destination.parent / folder_name
            self.events.put(
                ("resolved", str(archive), str(resolved_destination), title)
            )
        except Exception as exc:
            self.events.put(("error", str(exc), traceback.format_exc()))

    def _launch_extraction(self, archive: Path, destination: Path) -> None:
        self.progress.stop()
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("Đang kiểm tra archive và giải nén…")
        worker = threading.Thread(
            target=self._worker,
            args=(archive, destination),
            daemon=True,
        )
        worker.start()

    def _worker(self, archive: Path, destination: Path) -> None:
        try:
            def report(done: int, count: int, byte_done: int, byte_total: int) -> None:
                self.events.put(("progress", done, count, byte_done, byte_total))

            files, total_bytes = extract_zip_recovering_folders(archive, destination, report)
            self.events.put(("success", files, total_bytes, str(destination)))
        except Exception as exc:  # Show actionable errors in the GUI.
            self.events.put(("error", str(exc), traceback.format_exc()))

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "resolved":
                    _, archive_path, destination_path, title = event
                    destination = Path(destination_path)
                    self.destination_var.set(str(destination))
                    self.status_var.set(f"Tên mod: {title}. Đang chuẩn bị giải nén…")
                    if not self._confirm_overwrite(destination):
                        self._finish()
                        self.status_var.set("Đã hủy giải nén.")
                        continue
                    self._launch_extraction(Path(archive_path), destination)
                elif kind == "progress":
                    _, done, count, byte_done, byte_total = event
                    self.progress.stop()
                    self.progress.configure(mode="determinate", maximum=max(count, 1))
                    self.progress_var.set(done)
                    self.status_var.set(
                        f"Đang giải nén: {done}/{count} file — "
                        f"{byte_done:,}/{byte_total:,} byte"
                    )
                elif kind == "success":
                    _, files, total_bytes, destination = event
                    self._finish()
                    self.status_var.set(f"Hoàn tất: {files} file, {total_bytes:,} byte.")
                    messagebox.showinfo(
                        "Giải nén hoàn tất",
                        f"Đã giải nén {files} file vào:\n{destination}",
                        parent=self.root,
                    )
                elif kind == "error":
                    _, error, details = event
                    self._finish()
                    self.status_var.set("Không thể giải nén archive.")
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
