@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo   修复文档转换依赖（Word / Excel / PPT / PDF）
echo.
where python >nul 2>nul
if errorlevel 1 (
  echo [错误] 没找到 python 命令。
  pause
  exit /b 1
)
python -m pip install --disable-pip-version-check python-docx openpyxl python-pptx pymupdf
echo.
echo   完成。重新启动程序后即可上传 Word / Excel / PDF。
pause
