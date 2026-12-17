@echo off
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if errorlevel 1 (
    echo Python Launcher "py" not found. Install Python for Windows first.
    exit /b 1
)

py -c "import tkinter" >nul 2>nul
if errorlevel 1 (
    echo Tkinter is missing. Re-run the Python installer and enable Tcl/Tk and IDLE.
    exit /b 1
)

py -m pip install --upgrade pyinstaller
if errorlevel 1 exit /b 1

py -m PyInstaller --clean --noconfirm --onefile --windowed ^
  --name ZipFolderRepair ^
  --icon "assets\zip_folder_repair.ico" ^
  --add-data "assets\zip_folder_repair.ico;assets" ^
  "extract_zip_gui.py"
if errorlevel 1 exit /b 1

echo.
echo Build complete: dist\ZipFolderRepair.exe
endlocal
