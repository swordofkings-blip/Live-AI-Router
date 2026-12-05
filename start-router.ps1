<#
.SYNOPSIS
  Live AI Router (OpenAI互換 5段ゲートウェイ) を起動する (既定ポート: 8086)
  優先順位: -Python 引数 -> 環境変数 SECURE_ROUTER_PYTHON -> ローカル .venv -> 親フォルダの Hermes venv -> PATH 上の python
#>
param(
  [int]$Port = 8086,
  [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$baseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:SECURE_ROUTER_PORT = "$Port"
$env:SECURE_ROUTER_CONFIG = Join-Path $baseDir "router.json"

function Resolve-PythonExe {
  param([string]$Explicit, [string]$Dir)
  if ($Explicit -and (Test-Path $Explicit)) { return $Explicit }
  if ($env:SECURE_ROUTER_PYTHON -and (Test-Path $env:SECURE_ROUTER_PYTHON)) { return $env:SECURE_ROUTER_PYTHON }

  $localVenv = Join-Path $Dir ".venv\Scripts\python.exe"
  if (Test-Path $localVenv) { return $localVenv }

  $hermesRoots = @(
    (Join-Path (Split-Path -Parent $Dir) "installs"),
    $(if ($env:HERMES_HOME) { Join-Path $env:HERMES_HOME "installs" } else { "" }),
    (Join-Path $env:USERPROFILE ".hermes\installs")
  ) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -Unique

  foreach ($root in $hermesRoots) {
    $hermesPy = (Get-ChildItem $root -Recurse -Filter "python.exe" -ErrorAction SilentlyContinue |
      Where-Object { $_.FullName -match "venv" } | Select-Object -First 1).FullName
    if ($hermesPy) { return $hermesPy }
  }

  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

$py = Resolve-PythonExe -Explicit $Python -Dir $baseDir
if (-not $py) {
  throw "Python が見つかりません。PATH に python を通すか -Python または環境変数 SECURE_ROUTER_PYTHON を指定してください。"
}

Write-Host "========================================================"
Write-Host " Live AI Router (5-Stage OpenAI-Compatible Gateway)"
Write-Host " Endpoint: http://127.0.0.1:$Port/v1"
Write-Host " Settings: http://127.0.0.1:$Port/settings"
Write-Host " Python  : $py"
Write-Host "========================================================"
& $py (Join-Path $baseDir "server.py")
