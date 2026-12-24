# 設定 Tailscale Funnel 模式的開機自動啟動與每天備份（不開防火牆 443 埠）。
# 請用「系統管理員」身分開 PowerShell 執行：
#   powershell -ExecutionPolicy Bypass -File scripts\install-tasks-funnel.ps1
# 要移除：工作排程器裡刪掉「AI Relay」「AI Relay Backup」兩個工作。
#Requires -RunAsAdministrator
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot

$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -LogonType ServiceAccount -RunLevel Highest

# 1. 轉發站（Tailscale Funnel 模式）：開機啟動；異常結束每 1 分鐘重試；不設執行時間上限
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$root\scripts\start-relay-funnel.ps1`"" -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "AI Relay" -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) `
    -Settings $settings -Principal $principal -Force | Out-Null

# 2. 每天凌晨 4 點備份資料庫到 backups\，留最新 14 份
$backup = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$root\scripts\backup-relay.ps1`"" -WorkingDirectory $root
Register-ScheduledTask -TaskName "AI Relay Backup" -Action $backup -Trigger (New-ScheduledTaskTrigger -Daily -At 4am) `
    -Settings (New-ScheduledTaskSettingsSet -StartWhenAvailable) -Principal $principal -Force | Out-Null

Write-Host "完成！工作排程已建立：AI Relay（Tailscale Funnel 模式）、AI Relay Backup（每天 04:00）"
Write-Host "立即啟動：Start-ScheduledTask -TaskName 'AI Relay'"
Write-Host "紀錄檔在 $root\logs，備份在 $root\backups"
