@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=python"
where python >nul 2>nul || set "PY=D:\Programming\Python\Python310\python.exe"
echo 正在尝试登录校园网……
"%PY%" "%~dp0gdou_login.py" --once --wifi
echo.
echo 退出码 %errorlevel%（0=成功 / 1=失败）
pause
