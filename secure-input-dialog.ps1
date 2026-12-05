<#
.SYNOPSIS
  AI・チャットログを一切経由せず tags.json へ直接登録するローカル専用セキュア入力ダイアログ
.DESCRIPTION
  Windows 最前面にネイティブ入力ウィンドウを開き、入力された生値（住所・パスワード・電話番号等）を
  同ディレクトリの tags.json へ直接保存する。
  標準出力にはタグ名と種別のみを返し、生値は 1 バイトも出力しない。
.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\secure-input-dialog.ps1" -Tag "<自宅の住所>" -Type address
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\secure-input-dialog.ps1" -Tag "<パスワード>" -Type literal -Mask
#>
param(
  [string]$Tag = "<自宅の住所>",
  [ValidateSet("address", "phone", "literal")]
  [string]$Type = "address",
  [switch]$Mask,
  [string]$TagsPath = "",
  [switch]$SelfTest
)

if (-not $TagsPath) {
  $TagsPath = Join-Path $PSScriptRoot "tags.json"
}

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Normalize-TagName([string]$rawTag) {
  $t = ($rawTag -replace "\s+", "").Trim()
  if (-not $t) { $t = "<機密情報>" }
  if (-not $t.StartsWith("<")) { $t = "<" + $t }
  if (-not $t.EndsWith(">"))   { $t = $t + ">" }
  return $t
}

Add-Type -AssemblyName System.Security

function Protect-DpapiBase64([string]$plainText) {
  $bytes = [System.Text.Encoding]::UTF8.GetBytes($plainText)
  # CurrentUser スコープで Windows DPAPI 暗号化（復号鍵ファイル不要・別PC/別ユーザーでは復号不可）
  $enc = [System.Security.Cryptography.ProtectedData]::Protect(
    $bytes,
    $null,
    [System.Security.Cryptography.DataProtectionScope]::CurrentUser
  )
  return [Convert]::ToBase64String($enc)
}

function Save-SecureTag([string]$path, [string]$tagName, [string]$entryType, [string]$secretValue) {
  $dir = Split-Path -Parent $path
  if ($dir -and -not (Test-Path $dir)) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
  }

  $entries = New-Object System.Collections.Generic.List[object]
  if (Test-Path $path) {
    $rawJson = [System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
    if ($rawJson.Trim()) {
      $parsed = $rawJson | ConvertFrom-Json
      if ($parsed -and $parsed.entries) {
        foreach ($item in $parsed.entries) {
          # 同じタグ名が既にあれば新しい値で上書き更新する
          if ($item.tag -ne $tagName) {
            $entries.Add($item)
          }
        }
      }
    }
  }

  $newItem = [PSCustomObject]@{
    type          = $entryType
    protected_b64 = (Protect-DpapiBase64 $secretValue)
    tag           = $tagName
  }
  $entries.Add($newItem)

  $doc = [PSCustomObject]@{
    encryption = "windows-dpapi-current-user"
    entries    = $entries.ToArray()
  }
  $jsonOut = $doc | ConvertTo-Json -Depth 5
  # UTF-8 (BOMなし) で保存し Python json.loads と完全互換にする
  $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
  [System.IO.File]::WriteAllText($path, $jsonOut + "`n", $utf8NoBom)
}

if ($SelfTest) {
  $tmp = Join-Path $env:TEMP ("secure_tag_selftest_" + [guid]::NewGuid().ToString("N") + ".json")
  try {
    Save-SecureTag -path $tmp -tagName (Normalize-TagName $Tag) -entryType $Type -secretValue "SELFTEST_SECRET_VALUE_999"
    $saved = [System.IO.File]::ReadAllText($tmp, [System.Text.Encoding]::UTF8)
    if ($saved -match "SELFTEST_SECRET_VALUE_999") { throw "Plaintext leaked into file!" }
    if ($saved -notmatch "protected_b64") { throw "DPAPI field missing!" }
    # 標準出力には絶対に実値を含めない
    $res = [ordered]@{
      ok      = $true
      tag     = (Normalize-TagName $Tag)
      type    = $Type
      message = "DPAPI暗号化セルフテスト成功（ディスクにも標準出力にも平文は残りません）"
    } | ConvertTo-Json -Compress
    Write-Output $res
  } finally {
    Remove-Item -Path $tmp -Force -ErrorAction SilentlyContinue
  }
  exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$form = New-Object System.Windows.Forms.Form
$form.Text = "セキュアタグ登録コンテナ（ローカル専用・AI非公開）"
$form.Size = New-Object System.Drawing.Size(500, 290)
$form.StartPosition = "CenterScreen"
$form.FormBorderStyle = "FixedDialog"
$form.MaximizeBox = $false
$form.MinimizeBox = $false
$form.TopMost = $true
$form.Font = New-Object System.Drawing.Font("Yu Gothic UI", 9.5)

$lblNotice = New-Object System.Windows.Forms.Label
$lblNotice.Text = "※ ここに入力した内容は AI やチャット履歴には一切送信されず、ローカルの tags.json のみに保存されます。"
$lblNotice.Location = New-Object System.Drawing.Point(18, 14)
$lblNotice.Size = New-Object System.Drawing.Size(455, 34)
$lblNotice.ForeColor = [System.Drawing.Color]::DarkSlateBlue
$form.Controls.Add($lblNotice)

$lblTag = New-Object System.Windows.Forms.Label
$lblTag.Text = "タグ名:"
$lblTag.Location = New-Object System.Drawing.Point(18, 58)
$lblTag.Size = New-Object System.Drawing.Size(70, 24)
$form.Controls.Add($lblTag)

$txtTag = New-Object System.Windows.Forms.TextBox
$txtTag.Text = (Normalize-TagName $Tag)
$txtTag.Location = New-Object System.Drawing.Point(95, 55)
$txtTag.Size = New-Object System.Drawing.Size(210, 26)
$form.Controls.Add($txtTag)

$lblType = New-Object System.Windows.Forms.Label
$lblType.Text = "種別:"
$lblType.Location = New-Object System.Drawing.Point(318, 58)
$lblType.Size = New-Object System.Drawing.Size(42, 24)
$form.Controls.Add($lblType)

$cmbType = New-Object System.Windows.Forms.ComboBox
$cmbType.DropDownStyle = "DropDownList"
[void]$cmbType.Items.Add("address")
[void]$cmbType.Items.Add("literal")
$cmbType.SelectedItem = $Type
$cmbType.Location = New-Object System.Drawing.Point(362, 55)
$cmbType.Size = New-Object System.Drawing.Size(108, 26)
$form.Controls.Add($cmbType)

$lblVal = New-Object System.Windows.Forms.Label
$lblVal.Text = "保護したい実値:"
$lblVal.Location = New-Object System.Drawing.Point(18, 98)
$lblVal.Size = New-Object System.Drawing.Size(120, 24)
$form.Controls.Add($lblVal)

$txtVal = New-Object System.Windows.Forms.TextBox
$txtVal.Location = New-Object System.Drawing.Point(18, 124)
$txtVal.Size = New-Object System.Drawing.Size(452, 28)
if ($Mask) { $txtVal.UseSystemPasswordChar = $true }
$form.Controls.Add($txtVal)

$chkMask = New-Object System.Windows.Forms.CheckBox
$chkMask.Text = "入力文字を伏せ字（●）で隠す"
$chkMask.Checked = [bool]$Mask
$chkMask.Location = New-Object System.Drawing.Point(18, 160)
$chkMask.Size = New-Object System.Drawing.Size(260, 24)
$chkMask.Add_CheckedChanged({
  $txtVal.UseSystemPasswordChar = $chkMask.Checked
})
$form.Controls.Add($chkMask)

$btnSave = New-Object System.Windows.Forms.Button
$btnSave.Text = "セキュア登録"
$btnSave.Location = New-Object System.Drawing.Point(260, 202)
$btnSave.Size = New-Object System.Drawing.Size(110, 34)
$btnSave.DialogResult = [System.Windows.Forms.DialogResult]::OK
$form.AcceptButton = $btnSave
$form.Controls.Add($btnSave)

$btnCancel = New-Object System.Windows.Forms.Button
$btnCancel.Text = "キャンセル"
$btnCancel.Location = New-Object System.Drawing.Point(380, 202)
$btnCancel.Size = New-Object System.Drawing.Size(90, 34)
$btnCancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
$form.CancelButton = $btnCancel
$form.Controls.Add($btnCancel)

$form.Add_Shown({
  $form.Activate()
  $txtVal.Focus()
})

$dialogResult = $form.ShowDialog()
if ($dialogResult -eq [System.Windows.Forms.DialogResult]::OK) {
  $finalTag = Normalize-TagName $txtTag.Text
  $finalType = [string]$cmbType.SelectedItem
  $secretVal = $txtVal.Text.Trim()
  if (-not $secretVal) {
    Write-Output ([ordered]@{ ok = $false; message = "入力が空だったため登録をキャンセルしました。" } | ConvertTo-Json -Compress)
    exit 0
  }
  Save-SecureTag -path $TagsPath -tagName $finalTag -entryType $finalType -secretValue $secretVal
  # 標準出力にはタグ名のみ返し、実値は絶対に返さない
  Write-Output ([ordered]@{
    ok      = $true
    tag     = $finalTag
    type    = $finalType
    message = "セキュアタグ $finalTag をローカルコンテナへ登録しました（実値は AI・ログには非公開です）。"
  } | ConvertTo-Json -Compress)
} else {
  Write-Output ([ordered]@{ ok = $false; cancelled = $true; message = "ユーザーにより登録がキャンセルされました。" } | ConvertTo-Json -Compress)
}
