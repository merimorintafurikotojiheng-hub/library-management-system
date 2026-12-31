param([string]$Url)
foreach ($try in 1..90) {
  try {
    $r = Invoke-WebRequest $Url -TimeoutSec 5
    if ($r.StatusCode -eq 200) { "$Url answered"; exit 0 }
  } catch { Start-Sleep 1 }
}
Write-Error "$Url did not answer"
exit 1
