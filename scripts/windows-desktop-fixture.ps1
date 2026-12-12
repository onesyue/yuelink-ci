# Disposable hosted QA only. No password is read from CI, printed or written.
function New-DesktopSecret {
    $secret = [Security.SecureString]::new()
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    $bytes = [byte[]]::new(48)
    try {
        $rng.GetBytes($bytes)
        $sets = @('ABCDEFGHJKLMNPQRSTUVWXYZ','abcdefghijkmnpqrstuvwxyz','23456789','!-+.,:=')
        for ($index = 0; $index -lt $bytes.Length; $index++) {
            $set = $sets[$index % $sets.Count]
            $secret.AppendChar($set[$bytes[$index] % $set.Length])
        }
        $secret.MakeReadOnly()
        return $secret
    } finally {
        [Array]::Clear($bytes, 0, $bytes.Length)
        $rng.Dispose()
    }
}

function Remove-DesktopFixture($Account) {
    $sid = $Account.SID
    if ($Account.Name -notmatch '^YLTest[0-9a-f]{12}$' -or $sid.Value -notmatch '^S-1-5-21-[0-9-]+$' -or
        (Get-LocalUser -SID $sid).Name -ne $Account.Name) { throw 'Test user identity changed' }
    Remove-LocalUser -SID $sid
    if (@(Get-LocalUser | Where-Object { $_.SID -eq $sid }).Count) { throw 'Test user still exists' }
    $query = "SID='$($sid.Value)'"
    $expiry = [Diagnostics.Stopwatch]::StartNew()
    do {
        $rows = @(Get-CimInstance Win32_UserProfile -Filter $query)
        if ($rows.Count -eq 0) { break }
        if ($rows.Count -ne 1 -or $rows[0].SID -ne $sid.Value -or $rows[0].Special -or
            $rows[0].LocalPath -ne "$env:SystemDrive\Users\$($Account.Name)") { throw 'Unexpected profile identity' }
        if (-not $rows[0].Loaded) {
            Remove-CimInstance -InputObject $rows[0]
            break
        }
        Start-Sleep -Milliseconds 500
    } while ($expiry.Elapsed.TotalSeconds -lt 15)
    if (@(Get-CimInstance Win32_UserProfile -Filter $query).Count -or
        (Test-Path -LiteralPath "$env:SystemDrive\Users\$($Account.Name)")) { throw 'Test profile still exists' }
    Write-Host 'Disposable user and profile removed'
}

function Invoke-DesktopUser([ValidateSet('probe','observe')] $Phase, [PSCredential] $Credential, $Account) {
    $sid = $Account.SID.Value
    $output = Join-Path $stageDir "$Phase.log"
    $shell = Join-Path $PSHOME 'powershell.exe'
    $argsLine = '-NoProfile -NonInteractive -File "{0}\windows-desktop-user.ps1" -Phase {1} -Variant {2} -ExpectedSid {3} -ExpectedSession {4}' -f $stageDir, $Phase, $Variant, $sid, $session
    $options = @{
        FilePath = $shell
        ArgumentList = $argsLine
        WorkingDirectory = $stageDir
        RedirectStandardOutput = $output
        RedirectStandardError = "$stageDir\$Phase.err"
        Credential = $Credential
        LoadUserProfile = $true
        UseNewEnvironment = $true
        PassThru = $true
    }
    $observer = Start-Process @options
    # Windows PowerShell attaches by PID when alternate credentials are used.
    # Retain the process handle before waiting so ExitCode remains available.
    $handle = $observer.Handle
    if ($handle -isnot [IntPtr] -or $handle -eq [IntPtr]::Zero -or $handle -eq [IntPtr]::new(-1)) {
        throw 'Desktop observer handle unavailable'
    }
    $time = [Diagnostics.Stopwatch]::StartNew()
    $observed = $null
    while (-not $observer.WaitForExit(200)) {
        if ($time.Elapsed.TotalSeconds -gt $deadline + 30) { throw 'Desktop observer timed out' }
        if ($Phase -ne 'observe' -or $null -ne $observed) { continue }
        $active = @(Get-Process -Name yuelink -ErrorAction SilentlyContinue)
        if (-not $active.Count) { continue }
        $app = $active[0]
        if ($active.Count -ne 1 -or $app.SessionId -ne $session -or $app.Path -ne $exe) { throw 'Unexpected application process' }
        $instance = Get-CimInstance Win32_Process -Filter "ProcessId=$($app.Id)"
        $identity = Invoke-CimMethod -InputObject $instance -MethodName GetOwnerSid
        if ($identity.ReturnValue -ne 0 -or $identity.Sid -ne $sid) { throw 'Unexpected application user' }
        [WindowsDesktop]::RequireStandard($app)
        $observed = $app.Id
        Write-Host "Application medium integrity and non-elevated pid=$observed"
        Assert-ProgramIsolation
    }
    $observer.WaitForExit()
    if ($time.Elapsed.TotalSeconds -gt $deadline + 30) { throw 'Desktop observer timed out' }
    $lines = @(Get-Content -LiteralPath $output)
    $code = $observer.ExitCode
    if ($code -isnot [int]) { throw 'Desktop observer exit code unavailable' }
    if ($code -ne 0) {
        $reason = @($lines | Where-Object { $_ -cmatch '^Rejected phase=[a-z]{1,20}$' }) -join ','
        throw "Standard desktop $Phase failed code=$code $reason"
    }
    $expected = "Standard desktop session=$session phase=$Phase"
    if (-not $lines.Count -or $lines[0] -cne $expected) { throw 'Missing standard desktop control' }
    Write-Host $expected
    if ($Phase -eq 'probe') {
        if ($lines.Count -ne 1) { throw 'Unexpected probe output' }
        return
    }
    $limits = @{
        MaximumClose = $closeMs
        MinimumInterval = $interval * 1000
        MaximumElapsed = $deadline * 1000
        RequiredColors = $minimumColors
        RequiredPercent = $minimumPercent
    }
    $duration = Confirm-DesktopFrames -Records $lines -ApplicationId $observed @limits
    Write-Host $lines[1]
    Write-Host $lines[2]
    Assert-NoApplication
    Assert-ProgramIsolation
    Write-Host "WM_CLOSE exit=0 remaining=0 close_ms=$duration program_blocks=$($rules.Count)"
}

function Confirm-DesktopFrames(
    $Records, [int] $ApplicationId, [int] $MaximumClose, [int] $MinimumInterval,
    [int] $MaximumElapsed, [int] $RequiredColors, [int] $RequiredPercent
) {
    if ($ApplicationId -le 0 -or $Records.Count -ne 4) { throw 'Incomplete desktop observations' }
    if ($MaximumClose -le 0 -or $MinimumInterval -le 0 -or $MaximumElapsed -lt $MinimumInterval -or
        $RequiredColors -lt 2 -or $RequiredPercent -lt 1 -or $RequiredPercent -ge 100) {
        throw 'Invalid desktop limits'
    }
    $window = $null
    foreach ($line in $Records[1..2]) {
        if ($line.Length -gt 512 -or
            $line -cnotmatch "^Frame pid=$ApplicationId window=([1-9]\d*) elapsed_ms=(\d+) (\{[a-zA-Z0-9_,\x22: ]+\})$") {
            throw 'Unexpected frame record'
        }
        $current = $Matches[1]
        $elapsed = [int]$Matches[2]
        $raw = $Matches[3]
        if ($elapsed -gt $MaximumElapsed) { throw 'Late desktop frame' }
        # ConvertFrom-Json silently replaces duplicate keys. The restricted
        # frame format has six scalar fields and no colons in its values.
        if ([regex]::Matches($raw, ':').Count -ne 6) { throw 'Unexpected screen proof fields' }
        $sample = ConvertFrom-Json -InputObject $raw
        foreach ($field in 'widthDip','heightDip','colors','samples','nonModal') {
            if ($sample.$field -isnot [int] -and $sample.$field -isnot [long]) { throw 'Expected integer frame data' }
            if ($sample.$field -lt 0 -or $sample.$field -gt [int]::MaxValue) { throw 'Invalid frame data' }
        }
        if ($sample.sha256 -isnot [string] -or $sample.sha256 -cnotmatch '^[0-9a-f]{64}$' -or
            $sample.widthDip -lt 800 -or $sample.heightDip -lt 560 -or $sample.samples -lt 1000 -or
            $sample.colors -lt $RequiredColors -or $sample.colors -gt $sample.nonModal + 1 -or
            $sample.nonModal -ge $sample.samples -or
            $sample.nonModal * 100 -lt $sample.samples * $RequiredPercent) { throw 'Invalid screen proof' }
        if ($null -eq $window) {
            $window = $current
            $first = $elapsed
        } elseif ($window -ne $current -or $elapsed - $first -lt $MinimumInterval) {
            throw 'Different window or insufficient observation'
        }
    }
    if ($Records[3] -cnotmatch "^WM_CLOSE pid=$ApplicationId exit=0 close_ms=(\d+)$" -or
        [int]$Matches[1] -gt $MaximumClose) { throw 'Missing normal exit record' }
    return [int]$Matches[1]
}
