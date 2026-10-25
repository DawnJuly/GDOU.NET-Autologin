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
echo ============================================
echo  诊断：检测本机网络和校园网认证服务器
echo  （请在已连上校园网 Wi-Fi 的情况下运行）
echo ============================================
"%PY%" "%~dp0gdou_login.py" --probe
echo.
pause
