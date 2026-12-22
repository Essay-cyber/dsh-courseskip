@echo off
chcp 65001 >nul
set "PROFILE_DIR=%USERPROFILE%\.dsh\dsh-courseskip\edge-profile"
if not exist "%PROFILE_DIR%" mkdir "%PROFILE_DIR%"
echo 正在以独立配置目录和调试端口 9222 启动 Microsoft Edge...
echo 配置目录: %PROFILE_DIR%
echo （不影响你平时打开的 Edge；首次在该窗口登录课程账号后会自动保存登录态）
start "" msedge --remote-debugging-port=9222 --user-data-dir="%PROFILE_DIR%"
echo 启动完成！请在新弹出的 Edge 窗口中打开课程页面，然后让 DeepSeek Harness 启动 dsh-courseskip。
