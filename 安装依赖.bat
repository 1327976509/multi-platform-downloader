@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
set PYTHONDONTWRITEBYTECODE=1
set PYTHONIOENCODING=utf-8
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if not exist ".venv\Scripts\python.exe" (
  echo 未能创建环境，请安装 Python 3.10 或更新版本并加入 PATH。
  pause
  exit /b 1
)
".venv\Scripts\python.exe" bootstrap.py --install
if errorlevel 1 (
  echo 依赖安装失败，请检查网络后重试。
  pause
  exit /b 1
)
".venv\Scripts\python.exe" bootstrap.py
if errorlevel 1 (
  pause
  exit /b 1
)
pause
