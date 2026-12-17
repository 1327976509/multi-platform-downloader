@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONDONTWRITEBYTECODE=1
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1
set "APP_PYTHON=python"
if exist ".venv\Scripts\python.exe" set "APP_PYTHON=%~dp0.venv\Scripts\python.exe"
"%APP_PYTHON%" bootstrap.py
if errorlevel 1 (
  pause
  exit /b 1
)
for /f "delims=" %%P in ('call "%APP_PYTHON%" -c "import sys; print(sys.executable)"') do set "APP_PYTHON=%%P"
for %%P in ("%APP_PYTHON%") do set "APP_PYTHONW=%%~dpPpythonw.exe"
if not exist "%APP_PYTHONW%" (
  echo Python windowed executable was not found.
  pause
  exit /b 1
)
start "" "%APP_PYTHONW%" "%~dp0app.py"
exit /b 0
