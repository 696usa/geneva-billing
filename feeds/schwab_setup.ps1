# One-time setup on the office Windows PC. Run in PowerShell:
#   irm https://raw.githubusercontent.com/696usa/geneva-billing/main/feeds/schwab_setup.ps1 | iex
$base = Join-Path $env:LOCALAPPDATA 'GenevaBilling'
New-Item -ItemType Directory -Force -Path $base | Out-Null
Invoke-WebRequest 'https://raw.githubusercontent.com/696usa/geneva-billing/main/feeds/schwab_sync.ps1' -OutFile (Join-Path $base 'schwab_sync.ps1')
$folder = Read-Host 'Folder where Schwab Data Delivery saves files (e.g. C:\SchwabData)'
$key    = Read-Host 'Supabase service_role key'
@{ url = 'https://dfspitfvrwzxwmsdmwwr.supabase.co'; key = $key.Trim(); folder = $folder.Trim() } | ConvertTo-Json | Set-Content (Join-Path $base 'config.json')
$action  = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$base\schwab_sync.ps1`""
$trigger = New-ScheduledTaskTrigger -Daily -At 9:15am
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable
Register-ScheduledTask -TaskName 'Geneva Billing Schwab sync' -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Scheduled daily at 9:15 AM (runs on next start-up if the PC was off). Running once now..."
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $base 'schwab_sync.ps1')
