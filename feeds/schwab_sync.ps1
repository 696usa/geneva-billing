# Geneva Billing - Schwab Data Delivery sync
# Uploads each new Schwab position (RPS) and transaction (TRN) file from the Data Delivery
# download folder to the private Supabase bucket "custodian-feeds" under schwab/<filename>.
# Other Schwab files stay on this PC. Runs from Task Scheduler; safe to run repeatedly.
$ErrorActionPreference = 'Stop'
$base = Join-Path $env:LOCALAPPDATA 'GenevaBilling'
$cfg  = Get-Content (Join-Path $base 'config.json') -Raw | ConvertFrom-Json
$manifest = Join-Path $base 'uploaded.txt'
if (!(Test-Path $manifest)) { New-Item $manifest -ItemType File | Out-Null }
$done = @{}; Get-Content $manifest | ForEach-Object { if ($_) { $done[$_] = $true } }
$hdr = @{ Authorization = "Bearer $($cfg.key)"; apikey = $cfg.key }
$log = Join-Path $base 'sync.log'
function Log($m) { "$(Get-Date -Format s) $m" | Tee-Object -FilePath $log -Append }

# make sure the bucket exists (409/400 = already there)
try {
  Invoke-RestMethod -Method Post -Uri "$($cfg.url)/storage/v1/bucket" -Headers $hdr -ContentType 'application/json' `
    -Body '{"id":"custodian-feeds","name":"custodian-feeds","public":false}' | Out-Null
  Log "created bucket custodian-feeds"
} catch { }

$files = Get-ChildItem -Path $cfg.folder -File -Recurse -ErrorAction SilentlyContinue |
  Where-Object { $_.Length -gt 0 -and $_.Name -match '\.(RPS|TRN)(\.zip)?$' }
$n = 0; $bad = 0
foreach ($f in $files) {
  $key = "$($f.FullName)|$($f.Length)"
  if ($done[$key]) { continue }
  # each master account has a file with the same name; put the master number (from the file's first line) in front
  $up = $f.Name
  if ($f.Name -notmatch '^\d{6,}\.') {
    $first = Get-Content -LiteralPath $f.FullName -TotalCount 1 -ErrorAction SilentlyContinue
    if ($first -match '^H1\|[^|]*\|0*(\d+)\|') { $up = "$($Matches[1]).$($f.Name)" }
  }
  $uri = "$($cfg.url)/storage/v1/object/custodian-feeds/schwab/$([uri]::EscapeDataString($up))"
  try {
    Invoke-RestMethod -Method Post -Uri $uri -Headers ($hdr + @{ 'x-upsert' = 'true' }) -ContentType 'application/octet-stream' -InFile $f.FullName | Out-Null
    Add-Content $manifest $key; $n++; Log "uploaded $up ($($f.Length) bytes)"
  } catch { $bad++; Log "FAILED $up`: $($_.Exception.Message)" }
}
Log "done, $n new file(s), $bad failed, folder $($cfg.folder)"
