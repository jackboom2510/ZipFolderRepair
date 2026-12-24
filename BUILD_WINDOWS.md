# Build and use ZipFolderRepair

ZipFolderRepair remains a Python desktop application using Tkinter and the standard library.

## Build on Windows

1. Install Python 3 from python.org and include the Python Launcher (`py`) and Tcl/Tk.
2. Double-click `build_windows.bat` (or run it from Command Prompt).
3. The one-file executable is created at `dist\\ZipFolderRepair.exe` with the app icon.

Run from source with `python extract_zip_gui.py`. PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux.

## Features

- Choose one or more ZIP files and a parent Mods directory. The selected Mods folder is kept after extraction and restored on the next launch.
- Smart naming is the default: for a numeric ZIP stem, try the Steam Workshop title first; otherwise use `Name` in `manifest.xml`, then fall back to the ZIP filename. Explicit Steam, Manifest, and ZIP-name modes remain available.
- When the archive contains `manifest.xml`, the directory containing it becomes the mod root. Files at the same level and all descendants are grouped into one mod folder; wrapper directories above that root are omitted. If no manifest is found, extraction uses the ZIP root.
- Existing destination folders can be replaced, skipped, or kept as a named copy, with an option to cancel the whole batch. Renaming the original ZIP is only done after successful extraction and never overwrites an existing file.
- The **Tổng quan**, **Mods cục bộ**, and **Lịch sử hoạt động** pages include search, clickable sorting, per-table column visibility, and a **Lọc Latin** option. It removes Han and Hangul characters plus punctuation/symbols (for example `/`) from search/sort comparison text; on the local Mods page it also displays the manifest mod name with those characters removed while enabled. If filtering would leave the name empty, the original name remains visible. This is display-only: manifest files, folder names, ZIP names, and log data are unchanged.
- The complete activity history is searchable. New log entries store archive/folder basenames rather than absolute profile paths. The JSON Lines log is at `~/.zip_folder_repair/mods_log.jsonl`; preferences and visible-column choices are stored in `~/.zip_folder_repair/config.json`.
- The UI keeps its custom rounded Tkinter controls and responsive mode-card layout. Data tables use horizontal scrolling when the window is narrow.
- Version tracking compares Current (the extracted version) with Old (the installed version found from a matching mod manifest). Times are displayed in local `DD/MM @ hh:mm am/pm` format.
