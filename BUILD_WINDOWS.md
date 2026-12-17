# Build the Windows GUI executable

This project uses Tkinter, which is included with the standard Python installer for Windows when **Tcl/Tk and IDLE** is enabled.

1. Install Python 3 from python.org and include the Python Launcher (`py`) and Tcl/Tk.
2. Open this folder in File Explorer.
3. Double-click `build_windows.bat` (or run it from Command Prompt).
4. The one-file, windowed executable will be created at `dist\ZipFolderRepair.exe` with the custom icon from `assets\zip_folder_repair.ico`.

The optional Steam Workshop naming feature reads the numeric ID from a ZIP filename such as `3830180473.zip` and looks up its public title online. Leave the option unchecked to extract without a network lookup.

PyInstaller builds for the operating system on which it runs; it does not cross-compile a Windows `.exe` from Linux. The batch file therefore needs to be run on Windows.
