@echo off
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
  powershell -NoProfile -Command "Start-Process '%~f0' -Verb RunAs"
  exit /b
)
if exist .venv\Scripts\pythonw.exe (
  start "" .venv\Scripts\pythonw.exe app.py
  exit /b 0
)
where pythonw >nul 2>&1
if %errorlevel% equ 0 (
  start "" pythonw.exe app.py
  exit /b 0
)
echo Run Setup.cmd first or install Python 3.11+ with dependencies.
pause
exit /b 1
