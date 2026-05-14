param(
  [string]$TaskName = "AutoPrinter.ShopifyWatch"
)

$ErrorActionPreference = 'Stop'

$proc = Start-Process -FilePath 'schtasks.exe' -ArgumentList @(
  '/Delete',
  '/F',
  '/TN', $TaskName
) -NoNewWindow -PassThru -Wait

if ($proc.ExitCode -eq 0) {
  Write-Host "Removed scheduled task: $TaskName"
} else {
  Write-Host "Task not found: $TaskName"
}
