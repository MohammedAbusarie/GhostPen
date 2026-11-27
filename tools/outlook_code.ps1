<#
.SYNOPSIS
    Read the newest verification code out of the *running Outlook Classic* profile over COM.

.DESCRIPTION
    No password, no IMAP, no app password: the script talks to the Outlook profile that is already
    signed in on this machine (MAPI namespace, Inbox). It sorts the Inbox by ReceivedTime (newest
    first), keeps only mail that arrived after -AfterMinutes, matches the sender/subject hints and
    prints the extracted code on stdout as the ONLY stdout output, so a caller can consume it.

    Every read is appended to .recon/outlook_reads.jsonl so there is a durable record of what was
    seen (subject, sender, received time, matched code) without exposing anything to the console.

.PARAMETER AfterMinutes
    Only consider mail received in the last N minutes (default 20).

.PARAMETER FromHint
    Substring that must appear in the sender's address/name (default 'stealthwriter').

.PARAMETER SubjectHint
    Optional extra substring for the subject.

.PARAMETER WaitSeconds
    Poll until a code appears or this budget expires (default 0 = a single pass).

.PARAMETER Dump
    Print the newest N mail summaries (subject/sender/date) to stderr instead of a code. For
    verifying that the COM channel works, or for seeing whether a message ever arrived.

.PARAMETER DumpCount
    How many mail summaries -Dump prints (default 10).

.OUTPUTS
    stdout: the code (digits only) · stderr: diagnostics.
    Exit 0 code found/dumped · 3 nothing matched inside the window · 5 COM failure.
#>
[CmdletBinding()]
param(
    [int]$AfterMinutes = 20,
    [long]$AfterEpoch = 0,
    [string]$Store = '',
    [switch]$NoSync,
    [string]$FromHint = 'stealthwriter',
    [string]$SubjectHint = '',
    [string]$Address = '',
    [string]$Exclude = '',
    [int]$WaitSeconds = 0,
    [switch]$Dump,
    [int]$DumpCount = 10
)

$ErrorActionPreference = 'Stop'
# Any unexpected failure prints where it happened instead of a one-line "null-valued expression".
trap {
    [Console]::Error.WriteLine("FAIL line $($_.InvocationInfo.ScriptLineNumber): $($_.Exception.Message)")
    [Console]::Error.WriteLine($_.ScriptStackTrace)
    exit 7
}
$root = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$logDir = Join-Path $root '.recon'
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$logPath = Join-Path $logDir 'outlook_reads.jsonl'

function Get-Code([string]$text) {
    if (-not $text) { return $null }
    # Prefer a 6-digit run that sits next to the word "code"; fall back to any 4-8 digit run.
    $m = [regex]::Match($text, '(?i)(?:code|verification|otp)[^0-9]{0,40}([0-9]{4,8})')
    if ($m.Success) { return $m.Groups[1].Value }
    $m = [regex]::Match($text, '\b([0-9]{6})\b')
    if ($m.Success) { return $m.Groups[1].Value }
    $m = [regex]::Match($text, '\b([0-9]{4,8})\b')
    if ($m.Success) { return $m.Groups[1].Value }
    return $null
}

function Open-Inbox {
    try {
        $ol = New-Object -ComObject Outlook.Application
        $ns = $ol.GetNamespace('MAPI')
        # An IMAP account only pulls new mail on its own schedule, which can be minutes — too slow
        # for a code that lives a few minutes. Force a Send/Receive, but never while the Outbox holds
        # anything: that would send the operator's pending mail as a side effect.
        if (-not $NoSync) {
            try {
                $ns.SyncObjects.Item(1).Start()
            } catch { }
        }
        if (-not $Store) { return $ns.GetDefaultFolder(6) }   # olFolderInbox of the default store
        # A named store (for example an IMAP Gmail account added to the same profile) exposes its
        # Inbox under the store root, not through GetDefaultFolder.
        $names = @()
        foreach ($s in $ns.Stores) {
            $names += $s.DisplayName
            if ($s.DisplayName -ne $Store -and $s.DisplayName -notmatch [regex]::Escape($Store)) { continue }
            $root = $s.GetRootFolder()
            foreach ($f in $root.Folders) {
                if ($f.Name -eq 'Inbox') { return $f }
            }
        }
        [Console]::Error.WriteLine("store not found: '$Store' (available: " + ($names -join ' | ') + ")")
        exit 6
    } catch {
        [Console]::Error.WriteLine("COM failure: $($_.Exception.Message)")
        exit 5
    }
}

function Read-Recent($inbox, [datetime]$after) {
    $items = $inbox.Items
    $sorted = $false
    try { $items.Sort('[ReceivedTime]', $true); $sorted = $true } catch { }
    $found = @()
    # Only walk the head of the sorted collection: cheap, and no mail older than the window can win.
    for ($i = 1; $i -le $items.Count -and $found.Count -lt 60; $i++) {
        $m = $null
        try { $m = $items.Item($i) } catch { continue }
        if (-not $m) { continue }
        $received = $null
        try { $received = [datetime]$m.ReceivedTime } catch { }
        if ($received -and $received -lt $after) {
            if ($sorted) { break }
            continue
        }
        $class = ''
        try { $class = [string]$m.MessageClass } catch { }
        if ($class -and -not $class.StartsWith('IPM.Note')) { continue }
        $subject = ''
        $sender = ''
        $body = ''
        $to = ''
        try { $subject = [string]$m.Subject } catch { }
        try { $sender = ([string]$m.SenderName) + ' ' + ([string]$m.SenderEmailAddress) } catch { }
        try { $body = [string]$m.Body } catch { }
        try {
            $names = @()
            foreach ($rcp in $m.Recipients) { $names += [string]$rcp.Address }
            $to = ($names -join ', ')
        } catch { }
        try { if (-not $to) { $to = [string]$m.To } } catch { }
        $found += [pscustomobject]@{
            subject  = $subject
            sender   = $sender.Trim()
            to       = $to
            received = $received
            body     = $body
        }
    }
    return $found
}

$deadline = (Get-Date).AddSeconds([Math]::Max(0, $WaitSeconds))
if ($AfterEpoch -gt 0) {
    # Absolute cut-off (unix seconds), supplied by the caller as "the moment this sign-up was sent".
    # Built by hand: [datetime]::UnixEpoch only exists on .NET Core, and Windows PowerShell 5.1 is the
    # runtime that has the Outlook COM interop here.
    $epochZero = [datetime]::SpecifyKind([datetime]'1970-01-01', [System.DateTimeKind]::Utc)
    $after = $epochZero.AddSeconds($AfterEpoch).ToLocalTime()
} else {
    $after = (Get-Date).AddMinutes(-1 * [Math]::Max(1, $AfterMinutes))
}

$inbox = Open-Inbox
$syncObj = $null
try {
    $olApp = New-Object -ComObject Outlook.Application
    $syncObj = $olApp.GetNamespace('MAPI').SyncObjects.Item(1)
} catch { }
$lastSync = [datetime]::MinValue

while ($true) {
    if (-not $NoSync -and ((Get-Date) - $lastSync).TotalSeconds -ge 10) {
        try {
            if ($syncObj) { $syncObj.Start() }
        } catch { }
        $lastSync = Get-Date
    }
    $mails = Read-Recent $inbox $after

    if ($Dump) {
        [Console]::Error.WriteLine("store: " + $inbox.Store.DisplayName + " · candidates: " + $mails.Count)
        $i = 0
        foreach ($m in $mails) {
            if ($i -ge $DumpCount) { break }
            $i++
            $stamp = if ($m.received) { $m.received.ToString('yyyy-MM-dd HH:mm:ss') } else { '?' }
            $code = Get-Code ($m.subject + "`n" + $m.body)
            [Console]::Error.WriteLine(("[{0}] {1} | {2} | to={3} | {4} | code={5}" -f $i, $stamp, $m.sender, $m.to, $m.subject, $code))
        }
        exit 0
    }

    $excluded = @()
    if ($Exclude) { $excluded = $Exclude.Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ } }

    foreach ($m in $mails) {
        $haystack = ($m.sender + ' ' + $m.subject)
        if ($FromHint -and ($haystack -notmatch [regex]::Escape($FromHint))) { continue }
        if ($SubjectHint -and ($m.subject -notmatch [regex]::Escape($SubjectHint))) { continue }
        # When an address is given, prefer mail actually addressed to it. Exchange resolves its
        # recipients to X500 names, so the To field can be a DN with no '@': in that case the filter
        # is skipped rather than silently dropping every message.
        if ($Address -and $m.to -and ($m.to -match '@') -and ($m.to -notmatch ('(?i)' + [regex]::Escape($Address)))) { continue }
        $code = Get-Code ($m.subject + "`n" + $m.body)
        if (-not $code) { continue }
        if ($excluded -contains $code) { continue }
        $entry = [ordered]@{
            at       = (Get-Date).ToUniversalTime().ToString('o')
            store    = $inbox.Store.DisplayName
            subject  = $m.subject
            sender   = $m.sender
            to       = $m.to
            wanted   = $Address
            received = if ($m.received) { $m.received.ToUniversalTime().ToString('o') } else { $null }
            code_len = $code.Length
            code     = $code
        }
        Add-Content -Path $logPath -Value ($entry | ConvertTo-Json -Compress)
        Write-Output $code
        exit 0
    }

    if ((Get-Date) -ge $deadline) {
        [Console]::Error.WriteLine("no matching mail in window (window=${AfterMinutes}m, from='$FromHint')")
        exit 3
    }
    Start-Sleep -Seconds 5
}
