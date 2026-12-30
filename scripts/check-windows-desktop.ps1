# Dedicated GitHub-hosted VMs only. Setup changes machine-wide Windows state.
param(
    [Parameter(Mandatory)][ValidateSet('portable','setup')][string] $Variant,
    [switch] $IdentityOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:GITHUB_JOB -ne 'windows_desktop' -or
    $env:GITHUB_WORKFLOW_REF -notlike 'onesyue/yuelink-ci/.github/workflows/policy-ci.yml@refs/heads/*' -or
    $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or
    $env:RUNNER_OS -ne 'Windows' -or $env:PROCESSOR_ARCHITECTURE -ne 'AMD64' -or
    -not [Environment]::Is64BitProcess -or $env:GITHUB_REPOSITORY -ne 'onesyue/yuelink-ci') {
    throw 'Only the manual, native amd64 hosted desktop job may run this check'
}
$identity = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent())
$admin = $identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) { throw 'Installation and isolation require an administrative controller' }
$work = Join-Path $env:RUNNER_TEMP 'YueLinkDesktop'
$name = 'YLTest' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$stageDir = Join-Path ([Environment]::GetFolderPath('ProgramFiles')) $name
if ($stageDir -notmatch '^[A-Za-z]:\\Program Files\\YLTest[0-9a-f]{12}$' -or
    (Test-Path -LiteralPath $stageDir) -or (Test-Path -LiteralPath "$env:SystemDrive\Users\$name") -or
    @(Get-LocalUser | Where-Object { $_.Name -eq $name }).Count) { throw 'Not a fresh fixture' }
$portable = Join-Path $stageDir 'portable'
$setup = Join-Path $stageDir 'setup.exe'
$target = if ($Variant -eq 'setup') { Join-Path $stageDir 'installed' } else { $portable }
$exe = Join-Path $target 'yuelink.exe'
$programs = @('yuelink.exe','yuelink-service-helper.exe','yuelink-mihomo.exe')
$session = [Diagnostics.Process]::GetCurrentProcess().SessionId

. "$PSScriptRoot\windows-desktop-fixture.ps1"
. "$PSScriptRoot\windows-desktop-cache.ps1"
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
    $reparse = [IO.FileAttributes]::ReparsePoint
    foreach ($rootPath in "$work\portable", $target) {
        $rootItem = Get-Item -LiteralPath $rootPath -Force -ErrorAction Stop
        if (-not $rootItem.PSIsContainer -or ($rootItem.Attributes -band $reparse)) {
            throw 'Payload directory must be a real directory'
        }
    }
    if ($Variant -eq 'portable') {
        $marker = Join-Path $target 'portable\README.txt'
        if (-not (Test-Path -LiteralPath $marker -PathType Leaf) -or
            ((Get-Item -LiteralPath $marker -Force).Attributes -band $reparse)) {
            throw 'Portable edition marker file missing from extracted archive'
        }
    }
    $targetEntries = @(Get-ChildItem -LiteralPath $target -Recurse -Force)
    foreach ($entry in $targetEntries) {
        if ($entry.Attributes -band $reparse) {
            throw 'Installed payload must not contain symlinks or reparse points'
        }
    }
    $files = @(Get-ChildItem -LiteralPath "$work\portable" -File -Recurse -Force | Where-Object {
        $rel = $_.FullName.Substring("$work\portable".Length + 1)
        $Variant -eq 'portable' -or ($rel -ne 'clean.bat' -and $rel -notlike 'portable\*')
    })
    if ($files.Count -eq 0) {
        throw 'Empty portable reference tree'
    }
    $expectedRelatives = [Collections.Generic.HashSet[string]]::new([StringComparer]::OrdinalIgnoreCase)
    foreach ($file in $files) {
        if ($file.Attributes -band $reparse) {
            throw 'Portable reference tree must not contain symlinks or reparse points'
        }
        $relative = $file.FullName.Substring("$work\portable".Length + 1)
        $null = $expectedRelatives.Add($relative)
        $installed = Join-Path $target $relative
        if (-not (Test-Path -LiteralPath $installed -PathType Leaf) -or
            ((Get-Item -LiteralPath $installed -Force).Attributes -band $reparse)) {
            throw 'The installed tree differs from the signed portable reference'
        }
        if ((Get-FileHash -LiteralPath $installed -Algorithm SHA256).Hash -cne
            (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash) {
            throw 'The installed tree differs from the signed portable reference'
        }
    }
    if ($Variant -eq 'portable') {
        $actualFiles = @($targetEntries | Where-Object { -not $_.PSIsContainer })
        if ($actualFiles.Count -ne $expectedRelatives.Count) {
            throw 'Portable tree contains unexpected extra files'
        }
        foreach ($actualFile in $actualFiles) {
            $actualRel = $actualFile.FullName.Substring($target.Length + 1)
            if (-not $expectedRelatives.Contains($actualRel)) {
                throw 'Portable tree contains unexpected extra files'
            }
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
    Write-Host "Payload files=$($files.Count) machine=AMD64 exe=$((Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash)"
}

Assert-NoApplication
if ((Test-Path -LiteralPath "$env:ProgramFiles\YueLink") -or
    (Get-NetFirewallRule -DisplayName 'YueLink' -ErrorAction SilentlyContinue)) {
    throw 'Expected a pristine runner'
}
# Compile once in the controller's protected directory. Both logons must
# use this exact observer, without invoking a compiler in the new profile.
Add-Type -LiteralPath "$PSScriptRoot\WindowsCacheQuery.cs"
$null = New-Item -ItemType Directory -Path $stageDir
$observerPath = Join-Path $stageDir 'WindowsDesktop.dll'
Add-Type -LiteralPath "$PSScriptRoot\WindowsDesktop.cs" -OutputAssembly $observerPath -ReferencedAssemblies 'System.Drawing','System.Windows.Forms','System','System.Core'
$observerHash = (Get-FileHash -LiteralPath $observerPath -Algorithm SHA256).Hash
Add-Type -LiteralPath $observerPath
if ([WindowsDesktop].Assembly.Location -ne $observerPath) { throw 'Unexpected controller observer location' }
[WindowsDesktop]::ProveDesktop()
Write-Host "Interactive color control passed session=$session variant=$Variant"
$deadline = Read-DesktopBudget DESKTOP_WINDOW_TIMEOUT_SECONDS
$interval = Read-DesktopBudget DESKTOP_FRAME_INTERVAL_SECONDS
$poll = Read-DesktopBudget DESKTOP_WINDOW_POLL_SECONDS
$closeMs = 1000 * (Read-DesktopBudget DESKTOP_CLOSE_TIMEOUT_SECONDS)
$minimumColors = Read-DesktopBudget DESKTOP_MIN_FRAME_COLORS
$minimumPercent = Read-DesktopBudget DESKTOP_MIN_NONMODAL_PERCENT

# Only the controller writes the test programs under Program Files. The
# operator, installer and observer have separate roles on this disposable VM.
foreach ($file in 'windows-desktop-user.ps1','windows-desktop-profile.ps1') {
    Copy-Item -LiteralPath "$PSScriptRoot\$file" -Destination $stageDir
}
Copy-Item -LiteralPath "$work\portable" -Destination $portable -Recurse
if ($Variant -eq 'setup') {
    $setupSrc = Get-Item -LiteralPath "$work\setup.exe" -Force -ErrorAction Stop
    if ($setupSrc.PSIsContainer -or ($setupSrc.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Setup source must be a regular file'
    }
    Copy-Item -LiteralPath "$work\setup.exe" -Destination $setup
    if ((Get-FileHash -LiteralPath $setup -Algorithm SHA256).Hash -cne
        (Get-FileHash -LiteralPath "$work\setup.exe" -Algorithm SHA256).Hash) {
        throw 'Setup staging mismatch'
    }
}
@{ deadline=$deadline; interval=$interval; poll=$poll; closeMs=$closeMs; colors=$minimumColors; percent=$minimumPercent } |
    ConvertTo-Json -Compress | Set-Content -LiteralPath "$stageDir\limits.json" -Encoding Ascii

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
try { $baseline = @(Get-DesktopTaskSnapshot) } catch { $baseline = $null }
$secret = New-DesktopSecret
$account = $null
try {
    $since = [datetime]::UtcNow
    $account = New-LocalUser -Name $name -Password $secret -AccountExpires (Get-Date).AddMinutes(15) -UserMayNotChangePassword
    $users = [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545')
    if (-not @(Get-LocalGroupMember -SID $users | Where-Object { $_.SID -eq $account.SID }).Count) {
        Add-LocalGroupMember -SID $users -Member $account
    }
    $credential = [PSCredential]::new("$env:COMPUTERNAME\$name", $secret)
    Invoke-DesktopUser probe $credential $account
    Confirm-DesktopRegistration $account
    $cache = Get-DesktopCacheState $account $session $since $baseline
    Write-Host "Disposable cache after_probe=$cache"
    Write-Host 'Disposable profile registration verified'
    Assert-NoApplication
    Assert-ProgramIsolation
    if ($IdentityOnly) {
        Write-Host 'Windows identity only passed. No installer or application was started.'
        return
    }
    if ($Variant -eq 'setup') {
        Read-Signature $setup
        $installer = Start-Process -FilePath $setup -ArgumentList @('/VERYSILENT','/NORESTART','/SP-',('/DIR="' + $target + '"')) -PassThru
        if (-not $installer.WaitForExit(120000) -or $installer.ExitCode -ne 0) { throw 'Setup did not finish cleanly' }
        Write-Host 'Setup exit=0'
    } else {
        $portableDataRoot = Join-Path $portable 'portable'
        if (-not (Test-Path -LiteralPath $portableDataRoot -PathType Container)) {
            New-Item -ItemType Directory -Path $portableDataRoot | Out-Null
        }
        $acl = Get-Acl -LiteralPath $portableDataRoot
        $grant = [Security.AccessControl.FileSystemAccessRule]::new(
            $account.SID,
            [Security.AccessControl.FileSystemRights]::Modify,
            [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit',
            [Security.AccessControl.PropagationFlags]::None,
            [Security.AccessControl.AccessControlType]::Allow
        )
        $acl.SetAccessRule($grant)
        Set-Acl -LiteralPath $portableDataRoot -AclObject $acl
    }
    Assert-NoApplication
    Assert-ProgramIsolation
    Assert-Payload
    Invoke-DesktopUser observe $credential $account
    Wait-DesktopCache $account $session $since $baseline
    Wait-DesktopCacheFile $account $session $since
} finally {
    $secret.Dispose()
    if ($null -ne $account) { Remove-DesktopFixture $account }
}
