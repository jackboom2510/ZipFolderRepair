# Build and use the Windows mod manager

This app uses Tkinter, included with the standard Python installer for Windows when **Tcl/Tk and IDLE** is enabled.

1. Install Python 3 from python.org and include the Python Launcher (`py`) and Tcl/Tk.
2. Double-click `build_windows.bat` (or run it from Command Prompt).
3. The one-file, windowed executable is created at `dist\ZipFolderRepair.exe` with the icon in `assets\zip_folder_repair.ico`.

## Mod extraction and dashboard

- Select one or more ZIP files. Each archive gets its own folder under the parent `Mods` directory you choose for that batch.
- If a target folder already exists, choose **Thay thế folder cũ**, **Bỏ qua ZIP này**, or **Thêm bản sao**.
- The optional Steam title naming checkbox uses the numeric ZIP filename, such as `3830180473.zip`, for the Workshop lookup. A separate option can rename the original `.zip` to the detected Workshop title after extraction succeeds; existing ZIP names are never intentionally overwritten, and a numbered suffix is added when needed. Both options require numeric Workshop IDs and an internet connection. Numeric IDs are also looked up for Steam's published `time_updated` value so the dashboard can show the latest Workshop update time.
- The `Dashboard / Log` tab reads each extracted mod's `manifest.xml` (`ID`, `Name`, `Author`, `ModVersion`) and displays the local extraction time, Steam Workshop ID and update time, current version, latest version, and status.
- The `Mods cục bộ` tab scans direct child folders under the selected/current Mods root. It prefers the manifest `Name` over the folder name and shows both, along with manifest ID, author, version, and manifest status. Click any column heading in either the dashboard or local Mods table to sort; click again to reverse the order.
- No public structured `ModVersion` source is available from the Workshop metadata lookup, so `latest_version` and its comparison status are recorded as `Unknown` until a future source is added.
- The JSON Lines log is stored at `~/.zip_folder_repair/mods_log.jsonl` and the dashboard watches it for updates while the app is open. Timestamps in the UI are shown in the computer's local time using a Steam-like `DD/MM @ hh:mm am/pm` format; the log keeps ISO timestamps for machine processing.

PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux. Run `build_windows.bat` on Windows to produce the `.exe`.
