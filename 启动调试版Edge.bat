@echo off
setlocal EnableExtensions
chcp 65001 >nul

set "PROFILE_DIR=%USERPROFILE%\.dsh\dsh-courseskip\edge-profile"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"

set "EDGE_EXE="
if exist "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" set "EDGE_EXE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not defined EDGE_EXE if exist "%ProgramFiles%\Microsoft\Edge\Application\msedge.exe" set "EDGE_EXE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"
if not defined EDGE_EXE if exist "%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe" set "EDGE_EXE=%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe"

if not defined EDGE_EXE (
    for /f "tokens=2,*" %%A in ('reg query "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe" /ve 2^>nul') do (
        if exist "%%B" set "EDGE_EXE=%%B"
    )
)

if not defined EDGE_EXE (
    echo [错误] 未能自动找到 Microsoft Edge 安装路径（msedge.exe）。
    echo 请确认系统已安装 Microsoft Edge，或手动指定 msedge.exe 路径。
    pause
    exit /b 1
)

echo ============================================================
echo   dsh-courseskip 调试版 Microsoft Edge 启动器
echo ============================================================
echo 浏览器路径: %EDGE_EXE%
echo 独立配置目录: %PROFILE_DIR%
echo.
echo 正在以调试端口 9222 + 防最小化休眠参数启动 Edge...
echo （不影响你平时使用的 Edge；首次在该窗口登录网课后会自动保留登录态）
echo.

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if %errorlevel%==0 (
    echo [提示] 调试版 Edge（9222 端口）已在运行中，无需重复打开新窗口！
    echo 请直接在已打开的调试版 Edge 窗口中使用课程网页即可。
    ping -n 3 127.0.0.1 >nul
    exit /b 0
)

start "" "%EDGE_EXE%" --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%" --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --autoplay-policy=no-user-gesture-required --no-first-run

ping -n 3 127.0.0.1 >nul

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:9222/json/version' -TimeoutSec 3; if ($r.StatusCode -eq 200) { exit 0 } else { exit 1 } } catch { exit 1 }"
if %errorlevel%==0 (
    echo [成功] 调试版 Edge 已启动，且 9222 调试端口已就绪！
    echo 请在新弹出的 Edge 窗口中打开课程页面，然后让 DeepSeek Harness 启动 dsh-courseskip。
    ping -n 4 127.0.0.1 >nul
    exit /b 0
) else (
    echo [警告] 已尝试启动 Edge，但未检测到 9222 端口就绪。
    echo 常见原因：之前已打开过本独立目录的 Edge 窗口或后台进程尚未完全退出。
    echo 解决方法：请先关闭之前的调试版 Edge 窗口，再重新双击本脚本。
    pause
    exit /b 1
)
