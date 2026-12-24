# Build and use ZipFolderRepair

ZipFolderRepair is a local web application. The Python process handles ZIP inspection and file operations; the browser provides a responsive interface. It uses Python's standard library for the server and ZIP processing.

## Run from source

1. Install Python 3.
2. Run `python extract_zip_gui.py` from this folder.
3. The app opens `http://127.0.0.1:8765` in your default browser. Close the terminal or stop the process to exit.

The web UI works locally and does not upload the selected ZIPs to a remote service. Enter each ZIP's full local path on its own line and enter the existing destination Mods directory. This direct-path workflow also allows the app to safely rename the original ZIP after extraction.

## Build the Windows executable

1. Install Python 3 from python.org and include the Python Launcher (`py`).
2. Double-click `build_windows.bat` (or run it from Command Prompt).
3. The one-file executable is created at `dist\\ZipFolderRepair.exe` and opens the local web interface.

PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux.

## Features

- The default **Tự động** naming policy looks up a numeric ZIP stem on Steam first, then uses `Name` from `manifest.xml`, and finally falls back to the ZIP filename. Explicit Steam, Manifest, and ZIP-name modes remain available.
- The app finds `manifest.xml` at any ZIP depth. Its containing directory becomes the mod root: files at that level and everything below it are extracted together, while wrapper directories above the manifest are omitted. If the archive has no manifest, it extracts from the ZIP root.
- Existing destination folders can be replaced, skipped, or kept as a named copy; the user can cancel the whole batch. ZIP rename never overwrites an existing source file and is applied only after successful extraction.
- The **Tổng quan**, **Mods cục bộ**, and **Lịch sử hoạt động** pages support search, sorting, and configurable visible columns. The **Bỏ chữ Trung** option removes Han characters only from search/sort comparison strings; original names and logs remain unchanged.
- The full activity history is searchable. The persistent JSON Lines log is stored at `~/.zip_folder_repair/mods_log.jsonl`; app preferences are stored at `~/.zip_folder_repair/config.json`.
- The web layout adapts to desktop and narrow screens. Data tables scroll horizontally when needed, and the application remains on the user's computer.
- Version tracking compares Current (the extracted version) with Old (the version in the matching installed mod's manifest). The dashboard shows Workshop timestamps and local extraction time in `DD/MM @ hh:mm am/pm` format.
