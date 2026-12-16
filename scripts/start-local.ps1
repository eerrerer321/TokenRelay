# 內測快速啟動：同時開啟「客戶端」與「站長後台」，兩者都只限本機連線，不對外開放。
# 用法：powershell -ExecutionPolicy Bypass -File scripts\start-local.ps1
#       可選參數：-ClientPort 8001
param(
    [ValidateRange(1, 65535)]
    [int]$ClientPort = 8001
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

foreach ($p in @($localPort, $ClientPort)) {
    if (Test-LocalPortInUse $p) {
        [Console]::Error.WriteLine("錯誤：127.0.0.1:$p 已被占用（轉發站可能已在執行中）。請先停止現有服務再啟動。")
        exit 1
    }
}

# 防呆：確認沒有殘留上次正式模式開啟的 Tailscale Funnel，避免內測意外對外公開
$tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
if ($tsCmd) {
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $jsonText = (& $tsCmd.Source funnel status --json 2>$null) -join "`n"
        $statusExit = $LASTEXITCODE
        if ($statusExit -eq 0 -and $jsonText.Trim()) {
            $funnelObj = $jsonText | ConvertFrom-Json
            $activePorts = @()
            if ($null -ne $funnelObj.AllowFunnel) {
                foreach ($prop in $funnelObj.AllowFunnel.PSObject.Properties) {
                    if ($prop.Value -eq $true -and $prop.Name -match ':(\d+)$') {
                        $activePorts += [int]$Matches[1]
                    }
                }
            }
            $activePorts = $activePorts | Select-Object -Unique
            foreach ($fp in $activePorts) {
                Write-Host "偵測到 Tailscale Funnel（HTTPS 埠 $fp）仍在開啟，正在自動關閉以確保內測不對外開放..." -ForegroundColor Yellow
                & $tsCmd.Source funnel --https=$fp off
                if ($LASTEXITCODE -ne 0) {
                    [Console]::Error.WriteLine("錯誤：無法關閉 Tailscale Funnel（埠 $fp），為免誤對外開放已中止啟動。請手動執行：tailscale funnel --https=$fp off")
                    exit 1
                }
            }
            if ($activePorts.Count -eq 0) {
                Write-Host "已確認 Tailscale Funnel 未開啟（不會對外公開）。" -ForegroundColor DarkGray
            }
        } else {
            Write-Host "Tailscale 目前未連線，略過 Funnel 檢查。" -ForegroundColor DarkGray
        }
    } finally {
        $ErrorActionPreference = $prevPref
    }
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

Write-Host ""
Write-Host "================ 內測模式（僅限本機，不對外開放） ================" -ForegroundColor Cyan
Write-Host "  客戶端入口（模擬對外，/admin 會回 404）：http://127.0.0.1:$ClientPort" -ForegroundColor Green
Write-Host "  站長後台管理端（僅限本機）            ：http://localhost:$localPort/admin" -ForegroundColor Green
Write-Host "  按 Ctrl+C 可安全停止服務。" -ForegroundColor DarkGray
Write-Host "==================================================================" -ForegroundColor Cyan
Write-Host ""

& $python -m app.serve --public-proxy-port $ClientPort
exit $LASTEXITCODE
