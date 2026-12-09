@echo off
cd /d "%~dp0"
call .venv\bin\Activate.bat
python bot.py
pause