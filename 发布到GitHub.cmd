@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python 命令，请先安装 Python 3.9+ 并勾选 "Add to PATH"。
  pause
  exit /b 1
)
echo.
echo   正在把项目与 kb\ 知识库提交并推送到 GitHub ...
echo   仓库地址在「设置」里配置，或直接改 data\settings.json 的 github.repo_url
echo.
python app.py --repo-publish
echo.
echo   完成。若提示认证失败，请先在设置里填 GitHub 访问令牌（Token）。
pause
