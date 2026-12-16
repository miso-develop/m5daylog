@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not defined M5DAYLOG_PYTHON set "M5DAYLOG_PYTHON=python"
"%M5DAYLOG_PYTHON%" daylog.py --watch --release
if errorlevel 1 (
    pause
    exit /b 1
)
