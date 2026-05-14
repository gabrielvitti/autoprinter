param(
  [string]$Root = "$(Resolve-Path (Join-Path (Join-Path $PSScriptRoot '..') '..'))",
  [string]$TaskName = "AutoPrinter.ShopifyWatch",
  [int]$IntervalMinutes = 2
)

$ErrorActionPreference = 'Stop'

$scriptPath = Join-Path $PSScriptRoot 'shopify_watch.ps1'
if (-not (Test-Path $scriptPath)) {
  throw "Missing script: $scriptPath"
}

$ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$taskCommand = "`"$ps`" -WindowStyle Hidden -File `"$scriptPath`" -Root `"$Root`""
$taskArgs = @(
  '/Create',
  '/F',
  '/TN', $TaskName,
  '/SC', 'MINUTE',
  '/MO', $IntervalMinutes,
  '/RU', $env:USERNAME,
  '/TR', "`"$taskCommand`""
)

$proc = Start-Process -FilePath 'schtasks.exe' -ArgumentList $taskArgs -NoNewWindow -PassThru -Wait
if ($proc.ExitCode -ne 0) {
  throw "Failed to create scheduled task. schtasks.exe exit code: $($proc.ExitCode)"
}

Write-Host "Installed scheduled task: $TaskName"
Write-Host "Runs every $IntervalMinutes minute(s)."

# Run once immediately after install.
try {
  & $ps -File $scriptPath -Root $Root | Out-Null
  Write-Host "Ran once immediately."
} catch {
  Write-Host "Install complete; immediate run failed: $($_.Exception.Message)"
}

