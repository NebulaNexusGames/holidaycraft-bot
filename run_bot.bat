@echo off
title HolidayCraft Bot
cd /d "%~dp0"

if exist ".venv\bin\python.exe" (
    ".venv\bin\python.exe" -u bot.py
) else (
    python -u bot.py
)

pause
