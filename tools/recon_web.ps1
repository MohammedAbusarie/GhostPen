$ErrorActionPreference = 'Continue'
$ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
Set-Location 'F:\AOS-Humanizer'
New-Item -ItemType Directory -Force -Path .recon\chunks | Out-Null

$pages = @('humanizer', 'sign-up', 'sign-in', 'ai-detector', 'pricing', 'terms')
foreach ($p in $pages) {
    $out = ".recon\$p.html"
    try {
        $r = Invoke-WebRequest -Uri "https://stealthwriter.ai/$p" -UserAgent $ua -TimeoutSec 40
        [System.IO.File]::WriteAllText((Resolve-Path .recon).Path + "\$p.html", $r.Content)
        Write-Host ("== {0} status={1} bytes={2}" -f $p, $r.StatusCode, $r.Content.Length)
    }
    catch {
        Write-Host ("FAIL {0}: {1}" -f $p, $_.Exception.Message)
    }
}

Write-Host "`n=== /api/ strings in pages ==="
Get-ChildItem .recon -Filter *.html | ForEach-Object {
    $text = Get-Content -Raw $_.FullName
    $hits = [regex]::Matches($text, '/api/[A-Za-z0-9\-_/]+') | ForEach-Object { $_.Value } | Sort-Object -Unique
    if ($hits) { Write-Host ("{0}: {1}" -f $_.Name, ($hits -join ' ')) }
}

Write-Host "`n=== chunk inventory ==="
$known = @(Get-ChildItem .recon\chunks -Filter *.js | ForEach-Object { $_.Name })
$urls = @()
Get-ChildItem .recon -Filter *.html | ForEach-Object {
    $text = Get-Content -Raw $_.FullName
    $urls += [regex]::Matches($text, '/_next/static/[A-Za-z0-9\-_/\.]+\.js') | ForEach-Object { $_.Value }
}
$urls = $urls | Sort-Object -Unique
Write-Host ("unique chunk urls: {0}, already local: {1}" -f $urls.Count, $known.Count)
$new = @($urls | Where-Object { $known -notcontains (($_ -split '/')[-1]) })
Write-Host ("new to fetch: {0}" -f $new.Count)
foreach ($u in $new) {
    $name = ($u -split '/')[-1]
    try {
        Invoke-WebRequest -Uri ("https://stealthwriter.ai" + $u) -UserAgent $ua -TimeoutSec 30 -OutFile (".recon\chunks\$name")
    }
    catch { Write-Host ("FAIL {0}" -f $u) }
}
$sum = (Get-ChildItem .recon\chunks -Filter *.js | Measure-Object -Property Length -Sum)
Write-Host ("chunks local: {0} files, {1} MB" -f $sum.Count, [math]::Round($sum.Sum / 1MB, 2))
