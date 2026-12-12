@echo off
setlocal
cd /d "%~dp0"
title PeakCuts Clip Hunter
if not exist "venv\Scripts\activate.bat" goto :nosetup

call "venv\Scripts\activate.bat"
set PYTHONUTF8=1
set "PATH=%~dp0;%~dp0bin;%PATH%"

set "CHROME="
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set "CHROME=%LocalAppData%\Google\Chrome\Application\chrome.exe"

if defined CHROME goto :withchrome
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process 'http://localhost:5000'"
goto :server

:withchrome
start "" powershell -NoProfile -WindowStyle Hidden -Command "Start-Sleep -Seconds 3; Start-Process -FilePath '%CHROME%' -ArgumentList 'http://localhost:5000'"

:server
python app.py
echo.
echo PeakCuts stopped.
pause
exit /b 0

:nosetup
echo Virtual environment not found. Please run setup.bat first.
pause
exit /b 1
