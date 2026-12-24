# 正式啟動轉發站（Tailscale Funnel 模式：本機代理入口 + 本機後台）。
# 供 Windows「工作排程器」開機自動執行，也可手動執行；結束時不會關閉 Funnel，避免異常重啟或重開機時對外入口消失。
# 輸出寫進 logs\ 資料夾：relay-日期.out.log / relay-日期.err.log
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
$env:PYTHONIOENCODING = "utf-8"

# 1. 帳本版本檢查／自動備份升級（失敗則不開站，讓排程記錄非零退出碼）
$upProc = Start-Process -FilePath $python -ArgumentList "-m", "app.cli", "auto-upgrade" -WorkingDirectory $root `
    -NoNewWindow -Wait -PassThru -RedirectStandardOutput $outLog -RedirectStandardError $errLog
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
        & $tsExe funnel --bg --https=$HttpsPort "http://127.0.0.1:$ClientPort" *>> $outLog
        if ($LASTEXITCODE -ne 0) {
            "警告：啟用 Tailscale Funnel 失敗（exit=$LASTEXITCODE），先繼續啟動本機服務。" | Out-File -FilePath $errLog -Append -Encoding utf8
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
} else {
    "警告：找不到 tailscale.exe，略過 Funnel 自動設定。" | Out-File -FilePath $errLog -Append -Encoding utf8
}

# 3. 啟動轉發站（公開代理入口只綁 127.0.0.1 且封鎖 /admin；本機後台埠由 config.ini 決定）
$proc = Start-Process -FilePath $python -ArgumentList "-m", "app.serve", "--public-proxy-port", "$ClientPort" `
    -WorkingDirectory $root -NoNewWindow -Wait -PassThru `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog

if ($null -eq $proc -or $null -eq $proc.ExitCode) {
    exit 1
}
exit $proc.ExitCode
