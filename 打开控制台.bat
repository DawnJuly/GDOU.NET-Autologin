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
echo 正在启动本地网页控制台，随后会自动打开浏览器……
echo 如果没有自动打开，请复制下面打印的地址到浏览器打开（地址含本次会话令牌，请勿分享）。
echo 关闭本窗口，或点击页面上的「关闭控制台」，即可退出。
echo.
"%PY%" "%~dp0gdou_webui.py" %*
set "EXITCODE=%errorlevel%"
if not "%EXITCODE%"=="0" (
    echo.
    echo [错误] 控制台异常退出（退出码 %EXITCODE%）。
    echo 请查看上面的提示；如果提示端口被占用，可以换一个端口重试，例如：
    echo     打开控制台.bat --port 8765
    echo 也可以不带参数，让程序自动选择空闲端口。
    echo.
    pause
)
exit /b %EXITCODE%
