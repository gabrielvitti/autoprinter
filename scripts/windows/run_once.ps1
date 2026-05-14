param(
  [string]$Root = "$(Resolve-Path (Join-Path (Join-Path $PSScriptRoot '..') '..'))",
  [string]$OrdersRoot = "Automator"
)

$ErrorActionPreference = 'Stop'

$logDir = Join-Path $Root 'logs'
$logFile = Join-Path $logDir 'run_once.log'
$logErr = Join-Path $logDir 'run_once.err.log'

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
"[${($start).ToString('s')}] starting run once" | Add-Content -Path $logFile

try {
  $env:PYTHONPATH = (Join-Path $Root 'src')
  Push-Location $Root
  $configPath = Join-Path $Root 'config.yaml'
  $ordersPath = Join-Path $Root $OrdersRoot
  $cmd = "`"$python`" -m liene_bot --config `"$configPath`" run --root `"$ordersPath`""
  $cmd = "$cmd 1>> `"$logFile`" 2>> `"$logErr`""
  & cmd.exe /d /c $cmd | Out-Null
} catch {
  $_ | Out-String | Add-Content -Path $logErr
} finally {
  Pop-Location
}

$end = Get-Date
"[${($end).ToString('s')}] finished" | Add-Content -Path $logFile
