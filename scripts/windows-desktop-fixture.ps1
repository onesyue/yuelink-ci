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
    Wait-DesktopProfileRemoval $Account
    if (@(Get-LocalUser | Where-Object { $_.SID -eq $sid -or $_.Name -eq $Account.Name }).Count) {
        throw 'Test user reappeared'
    }
    Write-Host 'Disposable user and profile removed'
}

function Wait-DesktopProfileRemoval($Account) {
    $sid = $Account.SID
    $query = "SID='$($sid.Value)'"
    $path = "C:\Users\$($Account.Name)"
    $expiry = [Diagnostics.Stopwatch]::StartNew()
    $requested = $false
    $quiet = 0
    $absent = 0
    $state = 'pending'
    # Windows may release the profile registration and the directory at
    # different times. Submit at most one deletion to the profile provider.
    for ($poll = 0; $poll -lt 90 -and $expiry.Elapsed.TotalSeconds -lt 45; $poll++) {
        $rows = @(Get-CimInstance Win32_UserProfile -Filter $query -ErrorAction Stop)
        $exists = Test-Path -LiteralPath $path -ErrorAction Stop
        if ($rows.Count -eq 0) {
            $quiet = 0
            if ($exists) {
                $absent = 0
                $state = 'directory'
            } else {
                $state = 'confirming'
                $absent++
                if ($absent -ge 2) { return }
            }
        } else {
            $absent = 0
            if ($rows.Count -ne 1 -or $rows[0].SID -ne $sid.Value -or
                $rows[0].Special -ne $false -or $rows[0].LocalPath -ne $path -or
                $rows[0].Loaded -isnot [bool]) { throw 'Unexpected profile identity' }
            $state = 'registered'
            if ($rows[0].Loaded) {
                $quiet = 0
                $state = 'loaded'
            } elseif (-not $requested -and $exists) {
                # Let handles drain after the observer exits. Check the root
                # again just before asking Windows to remove this exact SID.
                $quiet++
                if ($quiet -ge 8) {
                    $folder = Get-Item -LiteralPath $path -Force -ErrorAction Stop
                    if (-not $folder.PSIsContainer -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                        throw 'Unexpected profile root'
                    }
                    Remove-CimInstance -InputObject $rows[0] -ErrorAction Stop
                    $requested = $true
                }
            } else {
                $quiet = 0
            }
        }
        Start-Sleep -Milliseconds 500
    }
    if ($requested -and $state -eq 'directory') {
        foreach ($summary in (Get-DesktopResidue $Account.Name)) {
            Write-Host "Desktop residue $summary"
        }
    }
    throw "Desktop profile cleanup timed out state=$state"
}

# Only summarize direct entries in these fixed locations. Never emit a name,
# error string, path or SID supplied by the filesystem or the test account.
function Get-DesktopResidue([string] $Name) {
    if ($Name -cnotmatch '\AYLTest[0-9a-f]{12}\z') { return 'unavailable' }
    $children = @{
        root = @{ AppData='data'; Documents='docs' }
        data = @{ Local='local'; LocalLow='low'; Roaming='roam' }
        local = @{ Microsoft='system'; Temp='temp'; D3DSCache='graphics'; CrashDumps='crash'; 'com.yueto'='localVendor' }
        system = @{ Windows='windows'; Edge='browser' }
        roam = @{ 'com.yueto'='vendor'; Microsoft='roamSystem' }
        vendor = @{ YueLink='app' }
        localVendor = @{ YueLink='localApp' }
    }
    $reparse = [IO.FileAttributes]::ReparsePoint
    $directory = [IO.FileAttributes]::Directory
    try {
        $parent = Get-Item -LiteralPath 'C:\Users' -Force -ErrorAction Stop
        if ($parent.FullName -ne 'C:\Users' -or ($parent.Attributes -band ($directory -bor $reparse)) -ne $directory) {
            return 'unavailable'
        }
        $pending = [Collections.Queue]::new()
        $seen = @{}
        $pending.Enqueue(@{ Area='root'; Path="C:\Users\$Name" })
        while ($pending.Count) {
            $next = $pending.Dequeue()
            $folder = Get-Item -LiteralPath $next.Path -Force -ErrorAction Stop
            if ($folder.FullName -ne $next.Path -or ($folder.Attributes -band ($directory -bor $reparse)) -ne $directory) {
                return 'unavailable'
            }
            $area = $next.Area
            $files = $dirs = $links = $capped = 0
            $lockFile = $cacheDir = 0
            foreach ($item in $folder.EnumerateFileSystemInfos()) {
                if ($files + $dirs + $links -ge 64) { $capped = 1; break }
                if ($item.Attributes -band $reparse) { $links++; continue }
                if ($area -eq 'windows') {
                    if ($item.Name -eq 'WebCacheLock.dat' -and -not ($item.Attributes -band $directory)) { $lockFile = 1 }
                    if ($item.Name -eq 'WebCache' -and ($item.Attributes -band $directory)) { $cacheDir = 1 }
                }
                if (-not ($item.Attributes -band $directory)) { $files++; continue }
                $dirs++
                if ($children.ContainsKey($area)) {
                    foreach ($key in $children[$area].Keys) {
                        if ([string]::Equals($key, $item.Name, [StringComparison]::OrdinalIgnoreCase)) {
                            $child = $children[$area][$key]
                            if ($seen.ContainsKey($child)) { return 'unavailable' }
                            $seen[$child] = $true
                            $pending.Enqueue(@{ Area=$child; Path="$($next.Path)\$key" })
                        }
                    }
                }
            }
            "$area f=$files d=$dirs l=$links capped=$capped"
            if ($area -eq 'windows') { "cache lock=$lockFile dir=$cacheDir" }
        }
    } catch { return 'unavailable' }
}

# A machine-generated logon environment can still include runner markers.
# Build an explicit block on a fresh start object for each disposable logon.
function Set-DesktopEnvironment(
    [Diagnostics.ProcessStartInfo] $Info, [string] $Name, [string] $Machine, [string] $System
) {
    $block = $Info.EnvironmentVariables
    $block.Clear()
    if ($Name -cnotmatch '\AYLTest[0-9a-f]{12}\z' -or $Machine -notmatch '\A[a-z0-9-]{1,15}\z' -or
        $System -ne 'C:\Windows\System32') { throw 'Invalid desktop environment source' }
    $userRoot = "C:\Users\$Name"
    $local = "$userRoot\AppData\Local"
    $shell = 'C:\Windows\System32\WindowsPowerShell\v1.0'
    $fields = @{
        SystemRoot = 'C:\Windows'
        windir = 'C:\Windows'
        SystemDrive = 'C:'
        ComSpec = 'C:\Windows\System32\cmd.exe'
        OS = 'Windows_NT'
        PROCESSOR_ARCHITECTURE = 'AMD64'
        USERDOMAIN = $Machine
        COMPUTERNAME = $Machine
        USERNAME = $Name
        USERPROFILE = $userRoot
        HOMEDRIVE = 'C:'
        HOMEPATH = "\Users\$Name"
        APPDATA = "$userRoot\AppData\Roaming"
        LOCALAPPDATA = $local
        TEMP = "$local\Temp"
        TMP = "$local\Temp"
        Path = "C:\Windows\System32;C:\Windows;$shell"
        ProgramData = 'C:\ProgramData'
        ProgramFiles = 'C:\Program Files'
        PSModulePath = "$shell\Modules"
    }
    foreach ($key in $fields.Keys) { $block.Add($key, $fields[$key]) }
    if ($block.Count -ne $fields.Count) { throw 'Unexpected desktop environment size' }
    foreach ($key in $fields.Keys) {
        if ($block[$key] -cne $fields[$key]) { throw 'Unexpected desktop environment value' }
    }
}

# Check Windows' registration independently of the supplied environment.
function Assert-DesktopRegistration([object[]] $Rows, [string] $Sid, [string] $Name) {
    if ($Rows.Count -ne 1 -or $Rows[0].SID -ne $Sid -or $Rows[0].Special -ne $false -or
        $Rows[0].Status -ne 0 -or $Rows[0].LocalPath -ne "C:\Users\$Name") {
        throw 'Unexpected registered desktop profile'
    }
}

# Raw provider errors may contain a SID or profile path.
function Confirm-DesktopRegistration($Account) {
    try {
        $profiles = @(Get-CimInstance Win32_UserProfile -Filter "SID='$($Account.SID.Value)'" -ErrorAction Stop)
        Assert-DesktopRegistration $profiles $Account.SID.Value $Account.Name
        $folder = Get-Item -LiteralPath $profiles[0].LocalPath -Force -ErrorAction Stop
        if (-not $folder.PSIsContainer -or ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw 'Unexpected desktop profile directory'
        }
    } catch {
        throw 'Desktop profile validation failed'
    }
}

function Start-DesktopObserver($Phase, [PSCredential] $Credential, $Account) {
    if ($PSVersionTable.PSEdition -cne 'Desktop' -or $PSVersionTable.PSVersion.Major -ne 5 -or
        $PSVersionTable.PSVersion.Minor -ne 1 -or -not [Environment]::Is64BitProcess -or
        $Account.Name -cnotmatch '^YLTest[0-9a-f]{12}$' -or $stageDir -ne "$env:SystemDrive\Program Files\$($Account.Name)" -or
        [Environment]::MachineName -ne $env:COMPUTERNAME -or
        $Account.SID.Value -notmatch '^S-1-5-21-[0-9-]+$' -or
        $Credential.UserName -cne "$env:COMPUTERNAME\$($Account.Name)") {
        throw 'Local Windows PowerShell profile required'
    }
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = Join-Path $PSHOME 'powershell.exe'
    if ($observerHash -cnotmatch '\A[A-F0-9]{64}\z') { throw 'Invalid observer binding' }
    $info.Arguments = '-NoProfile -NonInteractive -File "{0}\windows-desktop-user.ps1" -Phase {1} -Variant {2} -ExpectedSid {3} -ExpectedSession {4} -ExpectedObserverHash {5}' -f $stageDir, $Phase, $Variant, $Account.SID.Value, $session, $observerHash
    $info.WorkingDirectory = $stageDir
    $info.UseShellExecute = $false
    $info.UserName = $Account.Name
    $info.Domain = $env:COMPUTERNAME
    $info.Password = $Credential.Password
    $info.LoadUserProfile = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    Set-DesktopEnvironment $info $Account.Name ([Environment]::MachineName) ([Environment]::SystemDirectory)
    return [Diagnostics.Process]::Start($info)
}

function Invoke-DesktopUser([ValidateSet('probe','observe')] $Phase, [PSCredential] $Credential, $Account) {
    $time = [Diagnostics.Stopwatch]::StartNew()
    $observer = Start-DesktopObserver $Phase $Credential $Account
    try {
        Read-DesktopObservation $observer $Phase $Account.SID.Value $time
    } finally {
        try { $observer.StandardOutput.Dispose() } finally {
            try { $observer.StandardError.Dispose() } finally {
                try { $observer.StandardInput.Dispose() } finally { $observer.Dispose() }
            }
        }
    }
}

function Read-DesktopObservation($observer, $Phase, $sid, $time) {
    $handle = $observer.Handle
    if ($handle -isnot [IntPtr] -or $handle -eq [IntPtr]::Zero -or $handle -eq [IntPtr]::new(-1)) {
        throw 'Desktop observer handle unavailable'
    }
    $observer.StandardInput.Close()
    $output = [char[]]::new(4097)
    $errors = [char[]]::new(1025)
    $stdout = $observer.StandardOutput.ReadBlockAsync($output, 0, $output.Length)
    $stderr = $observer.StandardError.ReadBlockAsync($errors, 0, $errors.Length)
    $observed = $null
    while ($true) {
        $exited = $observer.WaitForExit(200)
        if ($time.Elapsed.TotalSeconds -gt $deadline + 30) { throw 'Desktop observer timed out' }
        foreach ($read in $stdout, $stderr) {
            if ($read.IsFaulted -or $read.IsCanceled) { throw 'Desktop observer stream failed' }
        }
        if (($stdout.IsCompleted -and $stdout.Result -ge $output.Length) -or
            ($stderr.IsCompleted -and $stderr.Result -ge $errors.Length)) {
            throw 'Desktop observer output exceeded limit'
        }
        if ($exited) {
            if ($stdout.IsCompleted -and $stderr.IsCompleted) { break }
            Start-Sleep -Milliseconds 25
            continue
        }
        if ($Phase -ne 'observe' -or $null -ne $observed) { continue }
        $active = @(Get-Process -Name yuelink -ErrorAction SilentlyContinue)
        if (-not $active.Count) { continue }
        $app = $active[0]
        if ($active.Count -ne 1 -or $app.SessionId -ne $session -or $app.Path -ne $exe) { throw 'Unexpected application process' }
        $instance = Get-CimInstance Win32_Process -Filter "ProcessId=$($app.Id)"
        $identity = Invoke-CimMethod -InputObject $instance -MethodName GetOwnerSid
        if ($identity.ReturnValue -ne 0 -or $identity.Sid -ne $sid) { throw 'Unexpected application user' }
        [WindowsDesktop]::RequireStandard($app, $sid)
        $observed = $app.Id
        Write-Host "Application medium integrity and non-elevated pid=$observed"
        Assert-ProgramIsolation
    }
    $text = [string]::new($output, 0, $stdout.Result) -creplace '\r?\n\z', ''
    $lines = @($text -split '\r?\n')
    $code = $observer.ExitCode
    if ($code -isnot [int]) { throw 'Desktop observer exit code unavailable' }
    if ($code -ne 0) {
        $reason = 'unattributed'
        if ($lines[-1] -cmatch '\ARejected phase=(identity|profile-source|known-folders|environment|marker|domain|computer|user|login|drive|stage|root|profile|roaming|appdata|local|localdata|existing-settings|temporary|observer-digest|observer-load|observer-path|integrity|token-read|token-query|token-denied|token-size|token-type|token-elevation|token-default-elevation|token-level|desktop|settings|launch|frames|close)\z') {
            $reason = $Matches[1]
        }
        # Only the diagnostic probe can relay a closed set of comparisons.
        $unknown = 'unknown|(?:error|length)[0-9]{1,10}'
        $pattern = "\AToken (open=(?:ok|$unknown) elevation=(?:zero|nonzero|$unknown) " +
            "type=(?:default|other|$unknown) integrity=(?:medium|other|$unknown) " +
            "owner=(?:match|other|$unknown) groups=(?:standard|admin|missing|disabled|$unknown))\z"
        if ($Phase -ceq 'probe' -and $reason.StartsWith('token-') -and
            $lines.Count -eq 2 -and $lines[0] -cmatch $pattern) {
            $reason += ' ' + $Matches[1]
        }
        throw "Standard desktop $Phase failed code=$code $reason"
    }
    if ($stderr.Result -gt 0) { throw 'Unexpected desktop observer diagnostics' }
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
