<#
.SYNOPSIS
  Live AI Router (および任意で Stage 2 PII Guard) を Windows ログオン時自動起動へ登録・解除する。
.EXAMPLE
  .\install-startup.ps1                 # ルーター (:8086) のみ自動起動登録
  .\install-startup.ps1 -IncludeGuard   # ルーター (:8086) + PII Guard (:8087) を自動起動登録
  .\install-startup.ps1 -Uninstall      # 自動起動タスクを解除
#>
param(
  [switch]$IncludeGuard,
  [switch]$Uninstall
)

$ErrorActionPreference = "Stop"
$baseDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$routerTask = "LiveAIRouter-Server"
$guardTask  = "LiveAIRouter-PIIGuard"

if ($Uninstall) {
  foreach ($t in @($routerTask, $guardTask)) {
    if (Get-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue) {
      Unregister-ScheduledTask -TaskName $t -Confirm:$false
      Write-Host "解除しました: $t"
    } else {
      Write-Host "未登録です: $t"
    }
  }
  exit 0
}

function Register-LogonScript {
  param([string]$TaskName, [string]$ScriptPath)
  $action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$ScriptPath`"" `
    -WorkingDirectory $baseDir
  $trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Days 0)
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
  Write-Host "登録しました: $TaskName -> $ScriptPath"
}

Register-LogonScript -TaskName $routerTask -ScriptPath (Join-Path $baseDir "start-router.ps1")

if ($IncludeGuard) {
  Register-LogonScript -TaskName $guardTask -ScriptPath (Join-Path $baseDir "start-guard.ps1")
}

Write-Host ""
Write-Host "次回 Windows ログオン時からバックグラウンドで自動起動します。"
Write-Host "解除したい場合は .\install-startup.ps1 -Uninstall を実行してください。"
