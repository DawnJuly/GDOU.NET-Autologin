@echo off
chcp 65001 >nul
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
call "%~dp0_find_python.bat"
if errorlevel 1 (
    echo.
    pause
    exit /b 1
)
echo 使用解释器：%PY%
echo 正在寻找校园网认证页……
"%PY%" "%~dp0gdou_login.py" --open-portal
echo.
pause
