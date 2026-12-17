# Build and use the Windows mod manager

This app uses Tkinter, included with the standard Python installer for Windows when **Tcl/Tk and IDLE** is enabled.

1. Install Python 3 from python.org and include the Python Launcher (`py`) and Tcl/Tk.
2. Double-click `build_windows.bat` (or run it from Command Prompt).
3. The one-file, windowed executable is created at `dist\ZipFolderRepair.exe` with the icon in `assets\zip_folder_repair.ico`.

## Mod extraction and dashboard

- Select one or more ZIP files. Each archive gets its own folder under the parent `Mods` directory you choose for that batch. If an archive is renamed, its entry in the ZIP list updates immediately to the new filename. The selected Mods folder is kept after extraction and restored the next time the app opens.
- The last naming mode, ZIP-rename setting, selected ZIP list, Mods paths, and window size are saved locally in `~/.zip_folder_repair/config.json`.
- The desktop UI uses a sidebar and custom rounded cards, mode selectors, and switches to keep the workflow closer to a small web app.
- If a target folder already exists, choose **Thay thế folder cũ**, **Bỏ qua ZIP này**, or **Thêm bản sao**.
- Folder naming defaults to the mod's `Name` in the ZIP's matching `manifest.xml`; if that value is missing or unreadable, it falls back to the ZIP filename without an `_extracted` suffix. You can instead choose the ZIP filename directly or look up the Steam Workshop title from a numeric ZIP filename such as `3830180473.zip`. Steam-generated folder names include the numeric ID (for example, `Title (3830180473)`). The optional ZIP-rename checkbox works with either Steam or manifest naming and renames the original `.zip` to the selected name after extraction succeeds. Existing ZIP names are not overwritten; a numbered suffix is used when needed. Steam lookups require an internet connection. Numeric IDs are also looked up for Steam's published `time_updated` value so the dashboard can show the latest Workshop update time.
- The `Dashboard / Log` tab reads each extracted mod's `manifest.xml` (`ID`, `Name`, `Author`, `ModVersion`) and displays the local extraction time, Steam Workshop ID and update time, downloaded `Current` version, previously installed `Old` version, and comparison status.
- The `Mods cục bộ` tab scans direct child folders under the selected/current Mods root. It prefers the manifest `Name` over the folder name and shows both, along with manifest ID, author, version, and manifest status. Click any column heading in either the dashboard or local Mods table to sort; click again to reverse the order.
- Version tracking compares `Current` (the version just extracted) with `Old` (the version in the matching installed mod's manifest). When no matching mod folder exists, `Old` is set to `Current`; matches prefer manifest ID, then manifest name or folder name. The status shows whether the mod was updated, downgraded, unchanged, or could not be compared.
- The JSON Lines log is stored at `~/.zip_folder_repair/mods_log.jsonl` and the dashboard watches it for updates while the app is open. Timestamps in the UI are shown in the computer's local time using a Steam-like `DD/MM @ hh:mm am/pm` format; the log keeps ISO timestamps for machine processing.

PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux. Run `build_windows.bat` on Windows to produce the `.exe`.
