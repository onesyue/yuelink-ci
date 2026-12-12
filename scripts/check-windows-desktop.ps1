# Dedicated GitHub-hosted VMs only. Setup changes machine-wide Windows state.
param([Parameter(Mandatory)][ValidateSet('portable','setup')][string] $Variant, [switch] $StandardLaunch)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -or
    -not [Environment]::Is64BitProcess -or $env:GITHUB_REPOSITORY -ne 'onesyue/yuelink-ci') {
    throw 'Only the manual, native amd64 hosted desktop job may run this check'
}
$identity = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
$admin = $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$work = Join-Path $env:RUNNER_TEMP 'YueLinkDesktop'
$portable = Join-Path $work 'portable'
$setup = Join-Path $work 'setup.exe'
$target = if ($Variant -eq 'setup') { Join-Path $work 'installed' } else { $portable }
$profileDir = Join-Path ([Environment]::GetFolderPath('ApplicationData')) 'com.yueto\YueLink'
$exe = Join-Path $target 'yuelink.exe'
$programs = @('yuelink.exe','yuelink-service-helper.exe','yuelink-mihomo.exe')
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId
Add-Type -Path "$PSScriptRoot\WindowsDesktop.cs" -ReferencedAssemblies 'System.Drawing','System.Windows.Forms','System','System.Core'

# Windows hosted jobs start elevated. Restrict only this disposable launch to
# the built-in Basic User level. A missing standard desktop is a failed check.
if ($StandardLaunch) {
    $phase = 'harness-role'
    try {
        if ($admin) { throw 'Only an ordinary user may launch the application' }
        $phase = 'harness-integrity'
        [WindowsDesktop]::RequireStandard([Diagnostics.Process]::GetCurrentProcess())
        $phase = 'start'
        $child = Start-Process -FilePath $exe -WorkingDirectory $target -PassThru
        $phase = 'application-integrity'
        [WindowsDesktop]::RequireStandard($child)
        Set-Content -LiteralPath "$work\launched.pid" -Value $child.Id -Encoding Ascii
    } catch {
        [IO.File]::WriteAllText("$work\launch.failed", $phase)
        throw
    }
    return
}
if (-not $admin) { throw 'Cannot enforce program isolation. No elevation will be requested' }
. "$PSScriptRoot\windows-desktop-firewall.ps1"

function Read-DesktopBudget([string] $Name) {
    $value = python -I -B "$PSScriptRoot\constants.py" $Name
    if ($LASTEXITCODE -ne 0 -or $value -notmatch '^\d+(\.\d+)?$') { throw "Missing budget $Name" }
    return [double]::Parse($value, [Globalization.CultureInfo]::InvariantCulture)
}

function Assert-NoApplication {
    if (Get-Process -Name 'yuelink*' -ErrorAction SilentlyContinue) { throw 'Application or helper exists' }
    if (Get-Service -Name 'yuelink*' -ErrorAction SilentlyContinue) { throw 'YueLink service exists' }
}

function Read-Signature([string] $Path) {
    $status = (Get-AuthenticodeSignature -LiteralPath $Path).Status.ToString()
    if ($status -ne 'NotSigned') { throw "Authenticode differs from the reviewed unsigned distribution ($status)" }
    Write-Host "Authenticode $(Split-Path -Leaf $Path)=$status"
}

function Assert-ProgramIsolation {
    if ((Get-Service MpsSvc).Status -ne 'Running') { throw 'Windows Firewall unavailable' }
    $profiles = @(Get-NetFirewallProfile -PolicyStore ActiveStore)
    if ($profiles.Count -ne 3 -or (($profiles.Name | Sort-Object) -join ',') -ne 'Domain,Private,Public' -or @($profiles | Where-Object {
        $_.Enabled -ne 'True' -or $_.AllowLocalFirewallRules -eq 'False'
    }).Count) {
        throw 'The active policy does not allow application isolation'
    }
    $inUse = @(Get-DesktopProfiles -Connections @(Get-NetConnectionProfile))
    foreach ($key in $rules.Keys) {
        $active = @(Get-NetFirewallRule -PolicyStore ActiveStore -Name $key)
        if ($active.Count -ne 1 -or $active[0].Name -ne $key) {
            throw 'Missing application firewall coverage (expected a unique active rule)'
        }
        $filters = @($active[0] | Get-NetFirewallApplicationFilter)
        if ($filters.Count -ne 1) { throw 'Missing application firewall coverage (expected a unique program)' }
        Assert-DesktopBlock -Rule $active[0] -Filter $filters[0] -Direction $rules[$key].direction `
            -Program $rules[$key].program -Profile $rules[$key].profile -ActiveProfiles $inUse
    }
    $after = @(Get-DesktopProfiles -Connections @(Get-NetConnectionProfile))
    if (Compare-Object $inUse $after) { throw 'Network profiles changed during verification' }
    Write-Host "ActiveStore program blocks verified=$($rules.Count) active=$($inUse -join ',')"
}

function Assert-Payload {
    $files = @(Get-ChildItem -LiteralPath $portable -File -Recurse -Force)
    foreach ($file in $files) {
        $relative = $file.FullName.Substring($portable.Length + 1)
        $installed = Join-Path $target $relative
        if ((Get-FileHash -LiteralPath $installed).Hash -ne (Get-FileHash -LiteralPath $file.FullName).Hash) {
            throw 'The installed tree differs from the signed portable reference'
        }
    }
    foreach ($name in $programs) { Read-Signature (Join-Path $target $name) }
    $reader = [IO.BinaryReader]::new([IO.File]::OpenRead($exe))
    try {
        $reader.BaseStream.Position = 0x3c
        $reader.BaseStream.Position = $reader.ReadUInt32()
        if ($reader.ReadUInt32() -ne 0x4550 -or $reader.ReadUInt16() -ne 0x8664) {
            throw 'Expected a native x64 application'
        }
    } finally { $reader.Dispose() }
    Write-Host "Payload files=$($files.Count) machine=AMD64 exe=$((Get-FileHash -LiteralPath $exe).Hash)"
}

Assert-NoApplication
if ((Test-Path -LiteralPath $profileDir) -or (Test-Path -LiteralPath "$env:ProgramFiles\YueLink") -or
    (Test-Path -LiteralPath "$work\installed") -or (Get-NetFirewallRule -DisplayName 'YueLink' -ErrorAction SilentlyContinue)) {
    throw 'Expected a pristine runner'
}
[WindowsDesktop]::ProveDesktop()
Write-Host "Interactive color control passed session=$session variant=$Variant"
$deadline = Read-DesktopBudget DESKTOP_WINDOW_TIMEOUT_SECONDS
$interval = Read-DesktopBudget DESKTOP_FRAME_INTERVAL_SECONDS
$poll = Read-DesktopBudget DESKTOP_WINDOW_POLL_SECONDS
$closeMs = 1000 * (Read-DesktopBudget DESKTOP_CLOSE_TIMEOUT_SECONDS)
$minimumColors = Read-DesktopBudget DESKTOP_MIN_FRAME_COLORS
$minimumPercent = Read-DesktopBudget DESKTOP_MIN_NONMODAL_PERCENT

# Application-specific blocks leave the disposable runner's control connection intact.
$rules = @{}
$paths = @($programs | ForEach-Object { Join-Path $target $_ })
if ($Variant -eq 'setup') { $paths += $setup }
foreach ($program in $paths) {
    foreach ($direction in 'Inbound','Outbound') {
        foreach ($profileName in 'Domain','Private','Public') {
            $key = 'DesktopCheck-' + [Guid]::NewGuid().ToString('N')
            New-NetFirewallRule -Name $key -DisplayName $key -Direction $direction -Action Block -Program $program -Profile $profileName | Out-Null
            $rules[$key] = @{ program = $program; direction = $direction; profile = $profileName }
        }
    }
}
Assert-ProgramIsolation
if ($Variant -eq 'setup') {
    Read-Signature $setup
    $installer = Start-Process -FilePath $setup -ArgumentList @('/VERYSILENT','/NORESTART','/SP-',('/DIR="' + $target + '"')) -PassThru
    if (-not $installer.WaitForExit(120000) -or $installer.ExitCode -ne 0) { throw 'Setup did not finish cleanly' }
    Write-Host 'Setup exit=0'
}
Assert-NoApplication
Assert-ProgramIsolation
Assert-Payload

# Never reuse a real profile. The ordinary default hides to the tray on Windows.
New-Item -ItemType Directory -Path $profileDir | Out-Null
$settings = [IO.File]::Open((Join-Path $profileDir 'settings.json'), [IO.FileMode]::CreateNew)
try {
    $fixture = '{"__schema_version":1,"closeBehavior":"exit","autoConnect":false,"bootAutoConnect":false}'
    $bytes = [Text.Encoding]::UTF8.GetBytes($fixture)
    $settings.Write($bytes, 0, $bytes.Length)
} finally { $settings.Dispose() }

$runAs = Join-Path $env:SystemRoot 'System32\runas.exe'
$shell = Join-Path $PSHOME 'powershell.exe'
foreach ($path in $shell, $PSCommandPath) {
    if ($path -notmatch '^[a-zA-Z]:\\[a-zA-Z0-9_\\.\-]+$' -or -not (Test-Path -LiteralPath $path -PathType Leaf)) {
        throw 'Unexpected Windows harness path'
    }
}
# Redirected console help varies with the host. Only the trusted harness may
# test Basic User. Both its own context and the application must pass inspection.
$levels = (& $runAs /showtrustlevels | Out-String).Replace([string][char]0, '')
$listed = $levels -match '0x0*20000\b'
Write-Host "Basic User listing exit=$LASTEXITCODE chars=$($levels.Length) listed=$listed"
$clock = [Diagnostics.Stopwatch]::StartNew()
$command = "$shell -NoProfile -NonInteractive -File $PSCommandPath -Variant $Variant -StandardLaunch"
& $runAs /trustlevel:0x20000 /machine:amd64 $command
if ($LASTEXITCODE -ne 0) { throw "Basic User harness launch failed ($LASTEXITCODE)" }
while (-not (Test-Path -LiteralPath "$work\launched.pid")) {
    if (Test-Path -LiteralPath "$work\launch.failed") {
        $phase = [IO.File]::ReadAllText("$work\launch.failed")
        if ($phase -notin 'harness-role','harness-integrity','start','application-integrity') { throw 'Invalid failure record' }
        throw "Basic User harness rejected phase=$phase"
    }
    if ($clock.Elapsed.TotalSeconds -ge $deadline) { throw 'Standard user application did not start' }
    Start-Sleep -Milliseconds (1000 * $poll)
}
$app = Get-Process -Id ([int](Get-Content -LiteralPath "$work\launched.pid"))
if ($app.Path -ne $exe -or $app.SessionId -ne $session) { throw 'Unexpected executable path or session' }
[WindowsDesktop]::RequireStandard($app)
Write-Host "Application medium integrity and non-elevated pid=$($app.Id)"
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
    Write-Host "Frame pid=$($app.Id) window=$window elapsed_ms=$elapsed $($frame | ConvertTo-Json -Compress)"
    if ($null -eq $first) {
        $first = $elapsed
        Start-Sleep -Milliseconds (1000 * $interval)
        continue
    }
    if ($elapsed - $first -lt 1000 * $interval -or $elapsed -gt 1000 * $deadline) { throw 'Frame timing failed' }
    Assert-ProgramIsolation
    if (-not [WindowsDesktop]::Owned($app, $window)) { throw 'Lost the captured window' }
    $timer = [Diagnostics.Stopwatch]::StartNew()
    if (-not $app.CloseMainWindow() -or -not $app.WaitForExit($closeMs)) { throw 'Normal close failed' }
    $timer.Stop()
    if ($app.ExitCode -ne 0 -or $timer.ElapsedMilliseconds -gt $closeMs -or [WindowsDesktop]::IsWindow($window)) {
        throw 'Window or process failed to close cleanly'
    }
    Assert-NoApplication
    Assert-ProgramIsolation
    Write-Host "WM_CLOSE exit=0 remaining=0 close_ms=$($timer.ElapsedMilliseconds) program_blocks=$($rules.Count)"
    return
}
throw 'Two attributable populated frames were not observed'
