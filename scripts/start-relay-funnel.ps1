# 正式啟動轉發站（Tailscale Funnel 模式：本機代理入口 + 本機後台）。
# 供 Windows「工作排程器」開機自動執行，也可手動執行；結束時不會關閉 Funnel，避免異常重啟或重開機時對外入口消失。
# 輸出寫進 logs\ 資料夾：relay-日期.out.log / relay-日期.err.log（服務本身）、
# relay-日期.upgrade.*.log（帳本升級）、relay-日期.funnel.log（對外入口，網站連不上先看這個）
param(
    [ValidateRange(1, 65535)]
    [int]$ClientPort = 8001,

    [ValidateSet(443, 8443, 10000)]
    [int]$HttpsPort = 443
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path $venvPython) { $venvPython } else { (Get-Command python).Source }

New-Item -ItemType Directory -Force (Join-Path $root "logs") | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$outLog = Join-Path $root "logs\relay-$stamp.out.log"
$errLog = Join-Path $root "logs\relay-$stamp.err.log"
# 每一步寫自己的檔案：Start-Process 的重新導向會先清空檔案，共用的話前一步的警告會消失
$upgradeLog = Join-Path $root "logs\relay-$stamp.upgrade"
$funnelLog = Join-Path $root "logs\relay-$stamp.funnel.log"
$env:PYTHONIOENCODING = "utf-8"

# 1. 帳本版本檢查／自動備份升級（失敗則不開站，讓排程記錄非零退出碼）
$upProc = Start-Process -FilePath $python -ArgumentList "-m", "app.cli", "auto-upgrade" -WorkingDirectory $root `
    -NoNewWindow -Wait -PassThru -RedirectStandardOutput "$upgradeLog.out.log" -RedirectStandardError "$upgradeLog.err.log"
if ($null -eq $upProc -or $upProc.ExitCode -ne 0) {
    exit $(if ($null -ne $upProc -and $null -ne $upProc.ExitCode) { $upProc.ExitCode } else { 1 })
}

# 2. 確保 Tailscale Funnel 指向本機代理埠（--bg 設定會由 tailscaled 保存）
$tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
$tsExe = if ($tsCmd) { $tsCmd.Source } elseif (Test-Path "C:\Program Files\Tailscale\tailscale.exe") {
    "C:\Program Files\Tailscale\tailscale.exe"
} else { $null }

if ($tsExe) {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        # 剛開機時 Tailscale 可能還沒準備好，隔幾秒再試；都失敗也要先把本機服務開起來
        for ($try = 1; $try -le 5; $try++) {
            $output = @(& $tsExe funnel --bg --https=$HttpsPort "http://127.0.0.1:$ClientPort" 2>&1 | ForEach-Object { "$_" })
            $code = $LASTEXITCODE
            $output | Out-File -FilePath $funnelLog -Append -Encoding utf8
            if ($code -eq 0) { break }
            $message = "警告：第 $try 次啟用 Tailscale Funnel 失敗（exit=$code）。"
            if ($try -eq 5) { $message += "對外網址可能連不上，請手動執行：tailscale funnel --bg --https=$HttpsPort http://127.0.0.1:$ClientPort" }
            $message | Out-File -FilePath $funnelLog -Append -Encoding utf8
            Write-Warning $message
            if ($try -lt 5) { Start-Sleep -Seconds 5 }
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
} else {
    $message = "警告：找不到 tailscale.exe，沒有設定對外入口。"
    $message | Out-File -FilePath $funnelLog -Append -Encoding utf8
    Write-Warning $message
}

# 3. 啟動轉發站（公開代理入口只綁 127.0.0.1 且封鎖 /admin；本機後台埠由 config.ini 決定）
$proc = Start-Process -FilePath $python -ArgumentList "-m", "app.serve", "--public-proxy-port", "$ClientPort" `
    -WorkingDirectory $root -NoNewWindow -Wait -PassThru `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog

if ($null -eq $proc -or $null -eq $proc.ExitCode) {
    exit 1
}
exit $proc.ExitCode
