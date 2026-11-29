@echo off
chcp 65001 >nul
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*context_hud.pyw*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo 已关闭 Antigravity 上下文悬浮窗。
timeout /t 1 /nobreak >nul
