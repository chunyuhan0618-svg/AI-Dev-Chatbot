@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python 命令，请先安装 Python 3.9+ 并勾选 "Add to PATH"。
  echo 或者双击 "安装到本机.cmd" 使用安装版。
  pause
  exit /b 1
)
python app.py --web
pause
