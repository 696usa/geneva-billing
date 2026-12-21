# One-time setup on the office Windows PC. Run in PowerShell:
#   irm https://raw.githubusercontent.com/696usa/geneva-billing/main/feeds/schwab_setup.ps1 | iex
$base = Join-Path $env:LOCALAPPDATA 'GenevaBilling'
New-Item -ItemType Directory -Force -Path $base | Out-Null
Invoke-WebRequest 'https://raw.githubusercontent.com/696usa/geneva-billing/main/feeds/schwab_sync.ps1' -OutFile (Join-Path $base 'schwab_sync.ps1') -UseBasicParsing

# find where Schwab Data Delivery saves files, from a file it already downloaded
Write-Host 'Looking for the Schwab Data Delivery download folder...'
$roots = @($env:USERPROFILE, $env:PUBLIC, 'C:\SchwabData', 'C:\Schwab', 'C:\SDD', 'C:\ProgramData') | Where-Object { $_ -and (Test-Path $_) }
$hit = Get-ChildItem -Path $roots -Recurse -File -Include 'CRS*.RPS', '*CRS*.RPS.zip' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$folder = $null
if ($hit) {
  $folder = $hit.DirectoryName
  if ((Split-Path $folder -Leaf) -match '^\d+$') { $folder = Split-Path $folder -Parent }   # dated / master-number subfolder: watch the parent
  Write-Host "Found: $folder"
} else {
  $folder = (Read-Host 'Could not find it. Paste the folder where Schwab Data Delivery saves files').Trim().Trim('"')
}
$key = (Read-Host 'Paste the Supabase service_role key').Trim()
@{ url = 'https://dfspitfvrwzxwmsdmwwr.supabase.co'; key = $key; folder = $folder } | ConvertTo-Json | Set-Content (Join-Path $base 'config.json')

$action   = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$base\schwab_sync.ps1`""
$trigger  = New-ScheduledTaskTrigger -Once -At 7:15am -RepetitionInterval (New-TimeSpan -Hours 1)   # every hour, forever
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable
Register-ScheduledTask -TaskName 'Geneva Billing Schwab sync' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host 'Scheduled every hour while this PC is on. Running once now...'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $base 'schwab_sync.ps1')
