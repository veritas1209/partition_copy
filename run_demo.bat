@echo off
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel% equ 0 (
    py -3 main.py --demo
) else (
    python main.py --demo
)
if errorlevel 1 pause
