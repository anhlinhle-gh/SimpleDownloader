@echo off
rem Tao dist\SimpleDownloader.exe
cd /d "%~dp0"
py -m pip install -q -r requirements.txt pyinstaller || exit /b 1
py -m PyInstaller --noconfirm --clean --onefile --windowed --name SimpleDownloader ^
  --specpath build --workpath build\v2 ^
  --exclude-module numpy --exclude-module PIL --exclude-module yt_dlp --exclude-module unittest ^
  main.py
