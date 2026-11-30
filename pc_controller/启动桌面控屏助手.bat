@echo off
chcp 65001 >nul
cd /d "%~dp0"
start "" pythonw.exe deskbot_pc.py
if errorlevel 1 (
    python.exe deskbot_pc.py
    pause
)
