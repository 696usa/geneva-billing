# Geneva Billing - Schwab Data Delivery sync
# Uploads any new file in the SDD download folder to the private Supabase bucket "custodian-feeds"
# under schwab/<filename>. Runs from Task Scheduler; safe to run repeatedly.
$ErrorActionPreference = 'Stop'
$base = Join-Path $env:LOCALAPPDATA 'GenevaBilling'
$cfg  = Get-Content (Join-Path $base 'config.json') -Raw | ConvertFrom-Json
$manifest = Join-Path $base 'uploaded.txt'
if (!(Test-Path $manifest)) { New-Item $manifest -ItemType File | Out-Null }
$done = @{}; Get-Content $manifest | ForEach-Object { if ($_) { $done[$_] = $true } }
$hdr = @{ Authorization = "Bearer $($cfg.key)"; apikey = $cfg.key }
$log = Join-Path $base 'sync.log'
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }

# make sure the bucket exists (409 = already there)
try {
  Invoke-RestMethod -Method Post -Uri "$($cfg.url)/storage/v1/bucket" -Headers $hdr -ContentType 'application/json' `
    -Body '{"id":"custodian-feeds","name":"custodian-feeds","public":false}' | Out-Null
  Log "created bucket custodian-feeds"
} catch { if ($_.Exception.Response.StatusCode.value__ -ne 409) { Log "bucket check: $($_.Exception.Message)" } }

$files = Get-ChildItem -Path $cfg.folder -File -Recurse | Where-Object { $_.Length -gt 0 }
$n = 0
foreach ($f in $files) {
  $key = "$($f.Name)|$($f.Length)"
  if ($done[$key]) { continue }
  $uri = "$($cfg.url)/storage/v1/object/custodian-feeds/schwab/$([uri]::EscapeDataString($f.Name))"
  try {
    Invoke-RestMethod -Method Post -Uri $uri -Headers ($hdr + @{ 'x-upsert' = 'true' }) -ContentType 'application/octet-stream' -InFile $f.FullName | Out-Null
    Add-Content $manifest $key; $n++; Log "uploaded $($f.Name) ($($f.Length) bytes)"
  } catch { Log "FAILED $($f.Name): $($_.Exception.Message)" }
}
Log "done, $n new file(s)"
