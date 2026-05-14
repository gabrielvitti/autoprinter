param(
  [string]$Root = "$(Resolve-Path (Join-Path (Join-Path $PSScriptRoot '..') '..'))"
)

$ErrorActionPreference = 'Stop'

$lockPath = Join-Path $env:TEMP 'liene_bot_shopify_watch.lock'
$logDir = Join-Path $Root 'logs'
$logFile = Join-Path $logDir 'shopify_watch.log'
$logOut = Join-Path $logDir 'shopify_watch.out.log'
$logErr = Join-Path $logDir 'shopify_watch.err.log'

# Acquire lock; if another run is active, exit so runs never overlap or queue.
$lockFile = $null
$lockDeadline = (Get-Date).AddSeconds(10)
while (-not $lockFile -and (Get-Date) -lt $lockDeadline) {
  try {
    $lockFile = [System.IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
  } catch {
    Start-Sleep -Seconds 1
  }
}
if (-not $lockFile) {
  New-Item -ItemType Directory -Force -Path $logDir | Out-Null
  "[${(Get-Date).ToString('s')}] another shopify watch run is active; exiting" | Add-Content -Path $logOut
  exit 0
}

New-Item -ItemType Directory -Force -Path $logDir | Out-Null

function Resolve-Python {
  param([string]$RootDir)
  $venv = Join-Path $RootDir '.venv\Scripts\python.exe'
  if (Test-Path $venv) { return $venv }
  $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
  if ($pyLauncher) {
    try {
      $exePath = & $pyLauncher.Path -3 -c "import sys; print(sys.executable)" 2>$null
      if ($exePath -and (Test-Path $exePath.Trim())) {
        return $exePath.Trim()
      }
    } catch {
      # Fall back to the launcher if querying fails.
      return $pyLauncher.Path
    }
    return $pyLauncher.Path
  }
  $py = Get-Command python.exe -ErrorAction SilentlyContinue
  if ($py) { return $py.Path }
  $py3 = Get-Command python3.exe -ErrorAction SilentlyContinue
  if ($py3) { return $py3.Path }
  return $null
}

$python = Resolve-Python -RootDir $Root
if (-not $python) {
  "[${(Get-Date).ToString('s')}] python not found" | Add-Content -Path $logErr
  exit 1
}

$start = Get-Date
"[${($start).ToString('s')}] starting shopify watch" | Add-Content -Path $logOut

try {
  $env:PYTHONPATH = (Join-Path $Root 'src')
  $env:LIENE_SILENT_LOGS = '1'
  $env:LIENE_WATCH = '1'
  $configPath = Join-Path $Root 'config.yaml'

  # Run python without cmd.exe to avoid console window flashes. Capture per-run output
  # and append into the long-lived logs.
  $stamp = (Get-Date).ToString('yyyyMMdd_HHmmss')
  $runStdout = Join-Path $logDir "shopify_watch.$stamp.stdout.log"
  $runStderr = Join-Path $logDir "shopify_watch.$stamp.stderr.log"

  $proc = Start-Process -FilePath $python `
    -ArgumentList @('-m','liene_bot','--config', $configPath,'shopify','run') `
    -WorkingDirectory $Root `
    -WindowStyle Hidden `
    -RedirectStandardOutput $runStdout `
    -RedirectStandardError $runStderr `
    -PassThru `
    -Wait

  if (Test-Path $runStdout) { Get-Content -Path $runStdout | Add-Content -Path $logFile }
  if (Test-Path $runStderr) { Get-Content -Path $runStderr | Add-Content -Path $logErr }

  if ($proc.ExitCode -ne 0) {
    "[${(Get-Date).ToString('s')}] python exited with code $($proc.ExitCode)" | Add-Content -Path $logErr
  }
} catch {
  $_ | Out-String | Add-Content -Path $logErr
} finally {
}

$end = Get-Date
"[${($end).ToString('s')}] finished" | Add-Content -Path $logOut

if ($lockFile) { $lockFile.Dispose() }
