@echo off
chcp 65001 >nul
set "PROFILE_DIR=%USERPROFILE%\.dsh\dsh-courseskip\edge-profile"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"
echo 正在以独立配置目录和调试端口 9222 启动 Microsoft Edge（已启用防最小化休眠与自动播放参数）...
echo 配置目录: %PROFILE_DIR%
echo （不影响你平时打开的 Edge；若之前已开过本调试版 Edge，请先将其完全关闭再重新双击本脚本以使防休眠参数生效）
start "" msedge --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%" --disable-background-timer-throttling --disable-backgrounding-occluded-windows --disable-renderer-backgrounding --autoplay-policy=no-user-gesture-required
echo 启动完成！请在新弹出的 Edge 窗口中打开课程页面，然后让 DeepSeek Harness 启动 dsh-courseskip。
