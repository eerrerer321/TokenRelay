# 排程備份轉發站資料庫。由「工作排程器」每天執行，也可以手動執行。
# 輸出寫進 logs\ 資料夾：backup-日期.out.log / backup-日期.err.log；失敗時必回傳非零結束碼。
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path $venvPython) { $venvPython } else { (Get-Command python).Source }

New-Item -ItemType Directory -Force (Join-Path $root "logs") | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$env:PYTHONIOENCODING = "utf-8"

$outLog = Join-Path $root "logs\backup-$stamp.out.log"
$errLog = Join-Path $root "logs\backup-$stamp.err.log"

$proc = Start-Process -FilePath $python -ArgumentList "-m", "app.cli", "backup", "--dir", "backups", "--keep", "14" `
    -WorkingDirectory $root -NoNewWindow -Wait -PassThru `
    -RedirectStandardOutput $outLog -RedirectStandardError $errLog

if ($null -eq $proc -or $null -eq $proc.ExitCode) {
    [Console]::Error.WriteLine("備份程序未回傳結束碼，請檢查 $errLog")
    exit 1
}
if ($proc.ExitCode -ne 0) {
    [Console]::Error.WriteLine("資料庫備份失敗（exit=$($proc.ExitCode)），請檢查 $errLog")
    exit $proc.ExitCode
}
exit 0
