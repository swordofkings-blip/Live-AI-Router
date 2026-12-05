@echo off
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$d='%~dp0'.TrimEnd('\'); " ^
  "$py=$null; " ^
  "foreach($r in @((Join-Path (Split-Path $d -Parent) 'installs'),$(if($env:HERMES_HOME){Join-Path $env:HERMES_HOME 'installs'}else{''}),(Join-Path $env:USERPROFILE '.hermes\installs'))){ " ^
  "  if($r -and (Test-Path $r)){ $f=(Get-ChildItem $r -Recurse -Filter 'python.exe' -ErrorAction SilentlyContinue | Where-Object {$_.FullName -match 'venv'} | Select-Object -First 1).FullName; if($f){$py=$f; break} } " ^
  "}; " ^
  "if(-not $py){ $c=Get-Command python -ErrorAction SilentlyContinue; if($c){$py=$c.Source} }; " ^
  "if(-not $py){ Write-Error 'Python が見つかりません。'; exit 1 }; " ^
  "& $py (Join-Path $d 'register-hermes.py') %*"
echo.
pause
