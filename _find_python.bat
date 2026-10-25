@echo off
rem ============================================================
rem  找一个可用的 Python 3.8+ 解释器，结果放进 PY 变量。
rem  依次尝试：GDOU_PYTHON 环境变量 -> PATH 里的 python -> py 启动器
rem  找到第一个能跑且版本 >= 3.8 的就用；找不到时 PY 为空并返回 1。
rem  想固定用某个版本：set GDOU_PYTHON=D:\Python\Python311\python.exe
rem ============================================================
set "PY="
set "_P="

if defined GDOU_PYTHON call :check "%GDOU_PYTHON%" && goto :done

for /f "delims=" %%p in ('where python 2^>nul') do call :check "%%p" && goto :done

for /f "delims=" %%p in ('py -3 -c "import sys;print(sys.executable)" 2^>nul') do call :check "%%p" && goto :done

goto :done

:check
rem 跳过「应用商店」的占位别名，免得误触后弹出微软商店
set "_P=%~1"
if not exist "%_P%" exit /b 1
echo "%_P%" | findstr /i /c:"WindowsApps" >nul && exit /b 1
"%_P%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if errorlevel 1 exit /b 1
set "PY=%_P%"
exit /b 0

:done
if not defined PY (
    echo.
    echo [错误] 没有找到可用的 Python 3.8 及以上版本。
    echo.
    echo   1^) 安装 Python 3.8 或更高版本：https://www.python.org/downloads/
    echo      安装时请勾选 "Add python.exe to PATH"
    echo   2^) 电脑上已经装了、但没加进 PATH：直接指定解释器路径，例如
    echo      set GDOU_PYTHON=D:\Python\Python311\python.exe
    echo      设置好之后再重新运行本脚本。
    echo.
    exit /b 1
)
exit /b 0
