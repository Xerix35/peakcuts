@echo off
setlocal
cd /d "%~dp0"
title PeakCuts Clip Hunter - Setup
echo.
echo ============================================================
echo   PeakCuts Clip Hunter - one-time setup
echo ============================================================
echo.

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY goto :nopython

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)" >nul 2>nul
if errorlevel 1 goto :nopython

if exist "venv\Scripts\python.exe" goto :havevenv
echo [1/3] Creating virtual environment...
%PY% -m venv venv
if errorlevel 1 goto :venvfail
goto :install

:havevenv
echo [1/3] Virtual environment already exists - reusing it.

:install
echo [2/3] Installing Python packages (Flask, yt-dlp, OpenCV, NumPy)...
call "venv\Scripts\activate.bat"
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if errorlevel 1 goto :pipfail

echo.
echo [3/3] Checking external tools...
echo.
set "HAVE_FFMPEG=0"
set "HAVE_TDL=0"
if exist "ffmpeg.exe" set "HAVE_FFMPEG=1"
if exist "bin\ffmpeg.exe" set "HAVE_FFMPEG=1"
where ffmpeg >nul 2>nul && set "HAVE_FFMPEG=1"
if exist "TwitchDownloaderCLI.exe" set "HAVE_TDL=1"
if exist "bin\TwitchDownloaderCLI.exe" set "HAVE_TDL=1"
where TwitchDownloaderCLI >nul 2>nul && set "HAVE_TDL=1"

if "%HAVE_FFMPEG%"=="1" (echo   FFmpeg ............... FOUND) else (echo   FFmpeg ............... MISSING)
if "%HAVE_TDL%"=="1" (echo   TwitchDownloaderCLI .. FOUND) else (echo   TwitchDownloaderCLI .. MISSING)
echo.

if "%HAVE_FFMPEG%"=="1" goto :ffok
echo ---- FFmpeg is REQUIRED ----
echo   1. Open https://www.gyan.dev/ffmpeg/builds/
echo   2. Download "ffmpeg-release-essentials.zip" and unzip it.
echo   3. Copy  bin\ffmpeg.exe  into THIS folder (next to app.py).
echo   Shortcut: run   winget install Gyan.FFmpeg   in a terminal.
echo.
:ffok

if "%HAVE_TDL%"=="1" goto :tdlok
echo ---- TwitchDownloaderCLI is needed for TWITCH chat analysis ----
echo   1. Open https://github.com/lay295/TwitchDownloader/releases
echo   2. Download the file named TwitchDownloaderCLI-...-Windows-x64.zip
echo   3. Copy TwitchDownloaderCLI.exe into THIS folder (next to app.py).
echo   (YouTube works without it.)
echo.
:tdlok

echo Setup finished. Double-click  run.bat  to start PeakCuts.
echo.
pause
exit /b 0

:nopython
echo [ERROR] Python 3.9 or newer was not found.
echo Install it from https://www.python.org/downloads/ and tick
echo "Add python.exe to PATH" in the installer, then run setup.bat again.
echo.
pause
exit /b 1

:venvfail
echo [ERROR] Could not create the virtual environment.
pause
exit /b 1

:pipfail
echo [ERROR] Package installation failed. Check your internet connection and try again.
pause
exit /b 1
