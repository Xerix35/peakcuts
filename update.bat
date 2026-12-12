@echo off
cd /d "%~dp0"
title PeakCuts - Update
set "PY="
if exist "venv\Scripts\python.exe" set "PY=venv\Scripts\python.exe"
if not defined PY where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (echo Python was not found. Install it from https://www.python.org/downloads/ & pause & exit /b 1)
rem Everything below runs from this ONE line, so the updater may safely replace this file while it runs.
%PY% update.py %* & echo. & pause & exit /b
