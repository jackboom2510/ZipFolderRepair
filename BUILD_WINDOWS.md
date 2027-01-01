# Build and use ZipFolderRepair

ZipFolderRepair remains a Python desktop application using Tkinter and the standard library.

## Build on Windows

1. Install Python 3 from python.org and include the Python Launcher (`py`) and Tcl/Tk.
2. Double-click `build_windows.bat` (or run it from Command Prompt).
3. The one-file executable is created at `dist\\ZipFolderRepair.exe` with the app icon.

Run from source with `python extract_zip_gui.py`. PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux.

## Features

- Choose one or more ZIP files and a parent Mods directory. Split archives named `xxxxx.zip`, `xxxxx (1).zip`, `xxxxx (2).zip`, and so on are grouped and extracted in order into one mod folder; select the unnumbered first part and all numbered parts consecutively. The selected Mods folder is kept after extraction and restored on the next launch.
- Smart naming is the default: for a numeric ZIP stem, try the Steam Workshop title first; otherwise use `Name` in `manifest.xml`, then fall back to the ZIP filename. Explicit Steam, Manifest, and ZIP-name modes remain available.
- When the archive contains `manifest.xml`, the directory containing it becomes the mod root. Files at the same level and all descendants are grouped into one mod folder; wrapper directories above that root are omitted. If no manifest is found, extraction uses the ZIP root.
- Existing destination folders can be replaced, skipped, or kept as a named copy, with an option to cancel the whole batch. Renaming the original ZIP is only done after successful extraction and never overwrites an existing file.
- The **Tổng quan**, **Mods cục bộ**, and **Lịch sử hoạt động** pages include a sequential **STT** column, search, clickable sorting, per-table column visibility, and a **Lọc Latin** option. STT is recalculated for the visible row order after filtering or sorting. The **Lọc Latin** option removes Han and Hangul characters plus punctuation/symbols (for example `/`) from search/sort comparison text; it also displays the Mod name without those characters on the Overview page and the manifest name on Local Mods. Hyphens joining word characters are retained. Parentheses and square brackets are preserved only when filtered content remains inside them; empty bracketed groups are removed. If one matching pair wraps the entire filtered name, its outer delimiters are stripped while the inner content remains. Once a group is retained, its punctuation and symbols are preserved while Han/Hangul characters are still filtered. If filtering would leave a name empty, the original name remains visible. This is display-only: source files and log data are unchanged. Overview/history rows use soft background colors for Updated, Unchanged, and Downgraded statuses. The Local Mods table keeps Manifest ID but no longer shows the separate Manifest-status column. A rescan warns and highlights duplicate mod identities (matching manifest ID, or name when no ID exists) when they appear with different ModVersion values.
- The complete activity history is searchable. New log entries store archive/folder basenames rather than absolute profile paths. The JSON Lines log is at `~/.zip_folder_repair/mods_log.jsonl`; preferences and visible-column choices are stored in `~/.zip_folder_repair/config.json`.
- The UI keeps its custom rounded Tkinter controls and responsive mode-card layout. Data tables use horizontal scrolling when the window is narrow.
- Version tracking compares Current (the extracted version) with Old (the installed version found from a matching mod manifest). Times are displayed in local `DD/MM @ hh:mm am/pm` format.
