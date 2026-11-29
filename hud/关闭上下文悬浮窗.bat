@echo off
chcp 65001 >nul
setlocal
set "AGY_HUD_SCRIPT=%~dp0context_hud.pyw"
powershell -NoProfile -Command "$target = [System.IO.Path]::GetFullPath($env:AGY_HUD_SCRIPT).ToLowerInvariant(); $find = { Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.Name -match '^(pythonw?|pyw?)\.exe$' -and $_.CommandLine -and $_.CommandLine -notmatch '(^|\s)--self-test(\s|$)' -and $_.CommandLine.ToLowerInvariant().Replace('/', '\').Contains($target) } }; $procs = & $find; if (-not $procs) { Write-Output '未检测到运行中的 Antigravity 上下文悬浮窗。'; exit 0 }; $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }; Start-Sleep -Milliseconds 300; if (& $find) { Write-Output '警告：部分悬浮窗进程尚未完全退出，请稍后重试。'; exit 1 } else { Write-Output '已关闭 Antigravity 上下文悬浮窗。'; exit 0 }"
timeout /t 1 /nobreak >nul
endlocal
