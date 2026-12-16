# 正式快速啟動：開啟本機「站長後台」，並透過 Tailscale Funnel 將「客戶端」以 HTTPS 對外開放。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\start-public.ps1
#       可選參數：-ClientPort 8001 -HttpsPort 443
param(
    [ValidateRange(1, 65535)]
    [int]$ClientPort = 8001,

    [ValidateSet(443, 8443, 10000)]
    [int]$HttpsPort = 443
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

function Get-LocalAdminPort([string]$ConfigPath) {
    $port = 8000
    if (-not (Test-Path $ConfigPath)) { return $port }
    $inServer = $false
    foreach ($line in Get-Content -Path $ConfigPath -Encoding UTF8) {
        if ($line -match '^\s*\[([^\]]+)\]\s*$') {
            $inServer = ($Matches[1].Trim().ToLower() -eq "server")
            continue
        }
        if ($inServer -and $line -match '^\s*local_port\s*=\s*(\d+)\s*$') {
            $port = [int]$Matches[1]
            break
        }
    }
    return $port
}

function Test-LocalPortInUse([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if (-not $ar.AsyncWaitHandle.WaitOne(200)) { return $false }
        $client.EndConnect($ar)
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

$configPath = Join-Path $root "config.ini"
if (-not (Test-Path $configPath)) {
    [Console]::Error.WriteLine("錯誤：找不到 config.ini，請先複製 config.example.ini 為 config.ini 並完成設定。")
    exit 1
}

$localPort = Get-LocalAdminPort $configPath
if ($ClientPort -eq $localPort) {
    [Console]::Error.WriteLine("錯誤：客戶端埠（$ClientPort）不可與本機後台埠（$localPort）相同。")
    exit 1
}

# 先確認埠未被占用，避免誤開第二份把既有服務的 Tailscale Funnel 關掉
foreach ($p in @($localPort, $ClientPort)) {
    if (Test-LocalPortInUse $p) {
        [Console]::Error.WriteLine("錯誤：127.0.0.1:$p 已被占用（轉發站可能已在執行中）。為免影響現有服務，已中止啟動。")
        exit 1
    }
}

$tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
if (-not $tsCmd) {
    [Console]::Error.WriteLine("錯誤：找不到 tailscale 指令，請先安裝並登入 Tailscale。")
    exit 1
}

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path $venvPython) { $venvPython } else { (Get-Command python).Source }
$env:PYTHONIOENCODING = "utf-8"

# 帳本版本比程式舊就先備份再升級（已是最新則略過）；失敗就不開站
& $python -m app.cli auto-upgrade
if ($LASTEXITCODE -ne 0) {
    [Console]::Error.WriteLine("錯誤：帳本版本檢查／升級失敗，已中止啟動，請看上方訊息。")
    exit 1
}

$target = "http://127.0.0.1:$ClientPort"
$funnelOpened = $false
$publicUrl = ""

$prevPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    Write-Host "正在開啟 Tailscale Funnel（HTTPS 埠 $HttpsPort → $target）..." -ForegroundColor Yellow
    & $tsCmd.Source funnel --bg --https=$HttpsPort $target
    if ($LASTEXITCODE -ne 0) {
        [Console]::Error.WriteLine("錯誤：開啟 Tailscale Funnel 失敗。請依上方訊息確認已登入 Tailscale，並於後台啟用 MagicDNS、HTTPS 與 Funnel。")
        exit 1
    }
    $funnelOpened = $true

    $jsonText = (& $tsCmd.Source funnel status --json 2>$null) -join "`n"
    if ($LASTEXITCODE -eq 0 -and $jsonText.Trim()) {
        $funnelObj = $jsonText | ConvertFrom-Json
        if ($null -ne $funnelObj.AllowFunnel) {
            foreach ($prop in $funnelObj.AllowFunnel.PSObject.Properties) {
                if ($prop.Value -eq $true -and $prop.Name -match "^(.+):$HttpsPort$") {
                    $hostName = $Matches[1]
                    $publicUrl = if ($HttpsPort -eq 443) { "https://$hostName" } else { "https://$hostName`:$HttpsPort" }
                    break
                }
            }
        }
    }
} finally {
    $ErrorActionPreference = $prevPref
}

Write-Host ""
Write-Host "================ 正式模式（Tailscale Funnel 對外開放） ================" -ForegroundColor Cyan
if ($publicUrl) {
    Write-Host "  客戶端對外網址（/admin 已封鎖回 404）：$publicUrl" -ForegroundColor Green
    Write-Host "  提醒：請確認 config.ini 的 [site] public_url = $publicUrl" -ForegroundColor Yellow
} else {
    Write-Host "  客戶端對外網址：請執行 tailscale funnel status 查詢" -ForegroundColor Green
}
Write-Host "  客戶端本機轉發埠                      ：http://127.0.0.1:$ClientPort" -ForegroundColor DarkGray
Write-Host "  站長後台管理端（僅限本機）            ：http://localhost:$localPort/admin" -ForegroundColor Green
Write-Host "  按 Ctrl+C 會停止服務並自動關閉 Tailscale Funnel。" -ForegroundColor DarkGray
Write-Host "  （若直接按視窗 X 關閉，請補跑 start-local.ps1 或 tailscale funnel --https=$HttpsPort off）" -ForegroundColor DarkGray
Write-Host "=======================================================================" -ForegroundColor Cyan
Write-Host ""

$exitCode = 0
try {
    & $python -m app.serve --public-proxy-port $ClientPort
    $exitCode = $LASTEXITCODE
} finally {
    if ($funnelOpened) {
        Write-Host ""
        Write-Host "正在關閉 Tailscale Funnel（HTTPS 埠 $HttpsPort）..." -ForegroundColor Yellow
        $prevCleanupPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & $tsCmd.Source funnel --https=$HttpsPort off
            if ($LASTEXITCODE -eq 0) {
                Write-Host "已關閉 Tailscale Funnel。" -ForegroundColor Green
            } else {
                [Console]::Error.WriteLine("警告：自動關閉 Tailscale Funnel 失敗，請手動執行：tailscale funnel --https=$HttpsPort off")
            }
        } finally {
            $ErrorActionPreference = $prevCleanupPref
        }
    }
}

exit $exitCode
