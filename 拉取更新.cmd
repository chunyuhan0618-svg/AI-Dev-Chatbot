@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python 命令。
  pause
  exit /b 1
)
echo.
echo   正在从 GitHub 拉取知识库更新 ...
echo.
python app.py --repo-pull
echo.
pause
