function Assert-ObserverDigest([string] $File, [string] $Expected) {
    $item = Get-Item -LiteralPath $File -Force -ErrorAction Stop
    if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        $Expected -cnotmatch '\A[A-F0-9]{64}\z' -or
        (Get-FileHash -LiteralPath $File -Algorithm SHA256 -ErrorAction Stop).Hash -cne $Expected) {
        throw 'Observer digest mismatch'
    }
}

function Set-IntegrityFailure([Exception] $Exception, [ref] $Failure) {
    $inner = $Exception.GetBaseException()
    if ($inner -isnot [InvalidOperationException]) { return }
    switch -CaseSensitive -Exact ($inner.Message) {
        'Cannot read the test process privilege level' { $Failure.Value = 'token-read' }
        'Token elevation query failed' { $Failure.Value = 'token-query' }
        'Token elevation read denied' { $Failure.Value = 'token-denied' }
        'Token elevation length mismatch' { $Failure.Value = 'token-size' }
        'A default, unsplit application token is required' { $Failure.Value = 'token-type' }
        'Nonzero elevation on a default medium token' { $Failure.Value = 'token-default-elevation' }
        'Elevated application context' { $Failure.Value = 'token-elevation' }
        'A medium-integrity application context is required' { $Failure.Value = 'token-level' }
    }
}

# Compare the token identity, Windows known folders and profile environment
# before the observer writes settings. Never log an environment value.
function Assert-DesktopProfile(
    [string] $Login, [string] $Machine, [string] $Stage, [string] $Root,
    [string] $Roaming, [string] $Local, [string[]] $Names, [hashtable] $Variables,
    [ref] $Failure
) {
    if ($Names -match '^(ACTIONS_|GITHUB_|RUNNER_|GH_TOKEN|SYSTEM_ACCESSTOKEN|CI$|DESKTOP_VARIANT$)') {
        $Failure.Value = 'marker'
        throw 'Unexpected CI environment'
    }
    $name = $Variables.User
    $drive = $Variables.Drive
    if (-not $Machine -or $Machine -ne $Variables.Domain) {
        $Failure.Value = 'domain'
    } elseif ($Machine -ne $Variables.Computer) {
        $Failure.Value = 'computer'
    } elseif ($name -cnotmatch '^YLTest[0-9a-f]{12}$') {
        $Failure.Value = 'user'
    } elseif ($Login -ne "$Machine\$name") {
        $Failure.Value = 'login'
    } elseif ($drive -notmatch '^[a-z]:$') {
        $Failure.Value = 'drive'
    } elseif ($Stage -ne "$drive\Program Files\$name") {
        $Failure.Value = 'stage'
    } elseif ($Root -ne "$drive\Users\$name") {
        $Failure.Value = 'root'
    } elseif ($Root -ne $Variables.Profile) {
        $Failure.Value = 'profile'
    } elseif ($Roaming -ne "$Root\AppData\Roaming") {
        $Failure.Value = 'roaming'
    } elseif ($Roaming -ne $Variables.Roaming) {
        $Failure.Value = 'appdata'
    } elseif ($Local -ne "$Root\AppData\Local") {
        $Failure.Value = 'local'
    } elseif ($Local -ne $Variables.Local) {
        $Failure.Value = 'localdata'
    } else {
        return
    }
    throw 'Unexpected desktop profile'
}
