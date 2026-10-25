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
echo 正在尝试登录校园网……
"%PY%" "%~dp0gdou_login.py" --once --wifi
echo.
echo 退出码 %errorlevel%（0=成功 / 1=失败）
pause
