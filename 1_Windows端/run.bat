@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist "PhoneMic.exe" (
    start "" "PhoneMic.exe"
    exit /b 0
)
python phonemic.py
if errorlevel 1 pause
