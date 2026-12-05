@echo off
rem Starts the KeyLinker GUI without a console window.
rem To put it on the desktop: right-click this file > Show more options > Send to > Desktop (create shortcut).
cd /d "%~dp0"
start "" ".venv\Scripts\pythonw.exe" "keylinker_app.py"
