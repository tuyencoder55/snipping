@echo off
cd /d "%~dp0"
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" pythonw snip_translate.py
) else (
    start "" python snip_translate.py
)
