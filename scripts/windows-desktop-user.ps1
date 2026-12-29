# Runs only under the trial's disposable local standard user.
param(
    [Parameter(Mandatory)][ValidateSet('probe','observe')][string] $Phase,
    [Parameter(Mandatory)][ValidateSet('portable','setup')][string] $Variant,
    [Parameter(Mandatory)][ValidatePattern('^S-1-5-21-[0-9-]+$')][string] $ExpectedSid,
    [Parameter(Mandatory)][int] $ExpectedSession,
    [Parameter(Mandatory)][ValidatePattern('\A[A-F0-9]{64}\z')][string] $ExpectedObserverHash
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$stage = 'identity'
try {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = [Security.Principal.WindowsPrincipal]::new($identity)
    $self = [Diagnostics.Process]::GetCurrentProcess()
    if ($identity.User.Value -ne $ExpectedSid -or $self.SessionId -ne $ExpectedSession -or
        $ExpectedSession -le 0 -or -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::User) -or
        $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Standard fixture identity required'
    }
    $stage = 'profile-source'
    . "$PSScriptRoot\windows-desktop-profile.ps1"
    $stage = 'known-folders'
    $profileRoot = [Environment]::GetFolderPath('UserProfile')
    $data = [Environment]::GetFolderPath('ApplicationData')
    $localData = [Environment]::GetFolderPath('LocalApplicationData')
    $stage = 'environment'
    $profileCheck = @{
        Login = $identity.Name
        Machine = [Environment]::MachineName
        Stage = $PSScriptRoot
        Root = $profileRoot
        Roaming = $data
        Local = $localData
        Names = @(Get-ChildItem Env: -Name)
        Variables = @{
            Computer = $env:COMPUTERNAME
            Domain = $env:USERDOMAIN
            Drive = $env:SystemDrive
            User = $env:USERNAME
            Profile = $env:USERPROFILE
            Roaming = $env:APPDATA
            Local = $env:LOCALAPPDATA
        }
    }
    Assert-DesktopProfile @profileCheck -Failure ([ref]$stage)
    $stage = 'existing-settings'
    $profileDir = Join-Path $data 'com.yueto\YueLink'
    if (Test-Path -LiteralPath $profileDir) { throw 'Existing app settings' }
    $stage = 'temporary'
    $env:TEMP = $env:TMP = Join-Path $localData 'Temp'
    $null = [IO.Directory]::CreateDirectory($env:TEMP)
    $stage = 'observer-digest'
    $observerPath = Join-Path $PSScriptRoot 'WindowsDesktop.dll'
    Assert-ObserverDigest $observerPath $ExpectedObserverHash
    $stage = 'observer-load'
    Add-Type -LiteralPath $observerPath
    $stage = 'observer-path'
    if ([WindowsDesktop].Assembly.Location -ne $observerPath) { throw 'Unexpected observer location' }
    $stage = 'integrity'
    try { [WindowsDesktop]::RequireStandard($self, $ExpectedSid) } catch {
        $note = $_.Exception.GetBaseException().Data['TokenObservation']
        if ($note -is [string]) { Write-Output "Token $note" }
        Set-IntegrityFailure $_.Exception ([ref]$stage)
        throw
    }
    $stage = 'desktop'
    [WindowsDesktop]::ProveDesktop()
    Write-Output "Standard desktop session=$ExpectedSession phase=$Phase"
    if ($Phase -eq 'probe') { exit 0 }

    $stage = 'settings'
    $target = if ($Variant -eq 'setup') { "$PSScriptRoot\installed" } else { "$PSScriptRoot\portable" }
    $exe = Join-Path $target 'yuelink.exe'
    $limits = Get-Content -LiteralPath "$PSScriptRoot\limits.json" -Raw | ConvertFrom-Json
    $deadline = $limits.deadline
    $poll = $limits.poll
    $minimumColors = $limits.colors
    $minimumPercent = $limits.percent
    $interval = $limits.interval
    $closeMs = $limits.closeMs
    $settingsDir = if ($Variant -eq 'portable') { Join-Path $target 'portable\data' } else { $profileDir }
    New-Item -ItemType Directory -Force -Path $settingsDir | Out-Null
    $settings = [IO.File]::Open((Join-Path $settingsDir 'settings.json'), [IO.FileMode]::CreateNew)
    try {
        $fixture = '{"__schema_version":1,"closeBehavior":"exit","autoConnect":false,"bootAutoConnect":false}'
        $bytes = [Text.Encoding]::UTF8.GetBytes($fixture)
        $settings.Write($bytes, 0, $bytes.Length)
    } finally { $settings.Dispose() }

    $stage = 'launch'
    $clock = [Diagnostics.Stopwatch]::StartNew()
    $app = Start-Process -FilePath $exe -WorkingDirectory $target -PassThru
    if ($app.Path -ne $exe -or $app.SessionId -ne $ExpectedSession) { throw 'Unexpected application' }
    [WindowsDesktop]::RequireStandard($app, $ExpectedSid)
    $stage = 'frames'
    $started = $app.StartTime
    $window = [IntPtr]::Zero
    $first = $null
    while ($clock.Elapsed.TotalSeconds -lt $deadline) {
        $app.Refresh()
        if ($app.HasExited) { throw "Application exited early $($app.ExitCode)" }
        Start-Sleep -Milliseconds (1000 * $poll)
        if ($window -eq [IntPtr]::Zero) {
            if (-not [WindowsDesktop]::Owned($app, $app.MainWindowHandle)) { continue }
            $window = $app.MainWindowHandle
            [WindowsDesktop]::Fit($app, $window)
            continue
        }
        $frame = [WindowsDesktop]::Sample($app, $window)
        if ($frame.colors -lt $minimumColors -or $frame.nonModal * 100 -lt $frame.samples * $minimumPercent) { continue }
        $engine = @($app.Modules | Where-Object { $_.FileName -eq "$target\flutter_windows.dll" })
        if ($engine.Count -ne 1 -or $app.StartTime -ne $started -or $app.Path -ne $exe) { throw 'Engine identity mismatch' }
        $elapsed = $clock.ElapsedMilliseconds
        Write-Output "Frame pid=$($app.Id) window=$window elapsed_ms=$elapsed $($frame | ConvertTo-Json -Compress)"
        if ($null -eq $first) {
            $first = $elapsed
            Start-Sleep -Milliseconds (1000 * $interval)
            continue
        }
        if ($elapsed - $first -lt 1000 * $interval -or $elapsed -gt 1000 * $deadline) { throw 'Frame timing failed' }
        if (-not [WindowsDesktop]::Owned($app, $window)) { throw 'Lost the captured window' }
        $stage = 'close'
        $timer = [Diagnostics.Stopwatch]::StartNew()
        if (-not $app.CloseMainWindow() -or -not $app.WaitForExit($closeMs)) { throw 'Normal close failed' }
        $timer.Stop()
        if ($app.ExitCode -ne 0 -or $timer.ElapsedMilliseconds -gt $closeMs -or [WindowsDesktop]::IsWindow($window)) {
            throw 'Window or process failed to close cleanly'
        }
        Write-Output "WM_CLOSE pid=$($app.Id) exit=0 close_ms=$($timer.ElapsedMilliseconds)"
        exit 0
    }
    throw 'Two attributable populated frames were not observed'
} catch {
    Write-Output "Rejected phase=$stage"
    exit 1
}
