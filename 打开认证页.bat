@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY=python"
where python >nul 2>nul || set "PY=D:\Programming\Python\Python310\python.exe"
echo 正在寻找校园网认证页……
"%PY%" "%~dp0gdou_login.py" --open-portal
echo.
pause
