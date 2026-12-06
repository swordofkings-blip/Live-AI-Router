<#
.SYNOPSIS
  ローカル PII ガード専用モデル Qwen3Guard-Gen-0.6B (既定・約462MB) または 4B を llama-server で起動する (既定ポート: 8087)
  優先順位: -LlamaServer 引数 -> 環境変数 LLAMA_SERVER_BIN -> .\bin\llama-server.exe -> PATH 上の llama-server
#>
param(
  [int]$Port = 8087,
  [switch]$UseCpu,
  [string]$LlamaServer = "",
  [string]$ModelPath = "",
  [string]$Alias = "",
  [string]$Device = "Vulkan0"
)

$ErrorActionPreference = "Stop"
$baseDir = Split-Path -Parent $MyInvocation.MyCommand.Path

function Resolve-LlamaServer {
  param([string]$Explicit, [string]$Dir)
  if ($Explicit -and (Test-Path $Explicit)) { return $Explicit }
  if ($env:LLAMA_SERVER_BIN -and (Test-Path $env:LLAMA_SERVER_BIN)) { return $env:LLAMA_SERVER_BIN }

  $localBin = Join-Path $Dir "bin\llama-server.exe"
  if (Test-Path $localBin) { return $localBin }

  $cmd = Get-Command llama-server -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }

  $grandParent = Split-Path -Parent (Split-Path -Parent $Dir)
  if ($grandParent -and (Test-Path $grandParent)) {
    $found = (Get-ChildItem $grandParent -Depth 3 -Filter "llama-server.exe" -ErrorAction SilentlyContinue | Select-Object -First 1).FullName
    if ($found) { return $found }
  }
  return $null
}

$server = Resolve-LlamaServer -Explicit $LlamaServer -Dir $baseDir
$m06 = Join-Path $baseDir "models\Qwen3Guard-Gen-0.6B.Q4_K_M.gguf"
$m4b = Join-Path $baseDir "models\Qwen3Guard-Gen-4B.Q4_K_M.gguf"

if ($ModelPath) {
  $model = $ModelPath
  $useAlias = if ($Alias) { $Alias } else { "qwen3guard-0.6b" }
} elseif (Test-Path $m06) {
  $model = $m06
  $useAlias = if ($Alias) { $Alias } else { "qwen3guard-0.6b" }
} else {
  $model = $m4b
  $useAlias = if ($Alias) { $Alias } else { "qwen3guard-4b" }
}

if (-not $server) {
  throw "llama-server.exe が見つかりません。PATH に通すか -LlamaServer または環境変数 LLAMA_SERVER_BIN を指定してください。"
}
if (-not (Test-Path $model)) {
  throw "Qwen3Guard モデルが見つかりません: $model"
}

if (-not $env:GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM) {
  $env:GGML_VK_DISABLE_HOST_VISIBLE_VIDMEM = "1"
}

$argsList = @(
  "-m", $model,
  "--host", "127.0.0.1",
  "--port", "$Port",
  "-c", "4096",
  "-np", "1",
  "-fa", "on",
  "--alias", $useAlias
)

if ($UseCpu) {
  $argsList += @("-ngl", "0")
  Write-Host "$useAlias (CPU mode) on http://127.0.0.1:$Port/v1"
} else {
  if ($Device) { $argsList += @("--device", $Device) }
  $argsList += @("-ngl", "99")
  Write-Host "$useAlias (GPU mode: $Device) on http://127.0.0.1:$Port/v1"
}

& $server @argsList