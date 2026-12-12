# Exercise the real output reader without creating accounts or starting a program.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\scripts\windows-desktop-fixture.ps1"
. "$PSScriptRoot\..\scripts\windows-desktop-profile.ps1"
. "$PSScriptRoot\..\scripts\windows-desktop-cache.ps1"

$profileInput = @{
    Login = 'HOST\YLTest0123456789ab'
    Machine = 'HOST'
    Stage = 'C:\Program Files\YLTest0123456789ab'
    Root = 'C:\Users\YLTest0123456789ab'
    Roaming = 'C:\Users\YLTest0123456789ab\AppData\Roaming'
    Local = 'C:\Users\YLTest0123456789ab\AppData\Local'
    Names = @('USERPROFILE', 'USERNAME', 'CI_DISABLED')
}
$variables = @{
    Computer = 'HOST'
    Domain = 'HOST'
    Drive = 'C:'
    User = 'YLTest0123456789ab'
    Profile = $profileInput.Root
    Roaming = $profileInput.Roaming
    Local = $profileInput.Local
}
$reason = 'environment'
Assert-DesktopProfile @profileInput -Variables $variables -Failure ([ref]$reason)
if ($reason -cne 'environment') { throw 'Unexpected successful profile diagnosis' }
function Test-ProfileRejection($InputData, $Values, [string] $Expected, [string] $Code) {
    $reason = 'environment'
    try { Assert-DesktopProfile @InputData -Variables $Values -Failure ([ref]$reason) } catch {
        if ($_.Exception.Message -ceq $Expected -and $reason -ceq $Code) { return }
        throw
    }
    throw 'Accepted a profile outside the desktop fixture'
}
$fieldCodes = @{
    User = 'user'; Domain = 'domain'; Computer = 'computer'; Drive = 'drive'
    Profile = 'profile'; Roaming = 'appdata'; Local = 'localdata'
}
foreach ($key in $variables.Keys) {
    $invalid = $variables.Clone()
    $invalid[$key] = 'other'
    Test-ProfileRejection $profileInput $invalid 'Unexpected desktop profile' $fieldCodes[$key]
}
$pathCodes = @{
    Login = 'login'; Machine = 'domain'; Stage = 'stage'
    Root = 'root'; Roaming = 'roaming'; Local = 'local'
}
foreach ($key in $pathCodes.Keys) {
    $invalid = $profileInput.Clone()
    $invalid[$key] = 'other'
    Test-ProfileRejection $invalid $variables 'Unexpected desktop profile' $pathCodes[$key]
}
foreach ($variable in 'CI','DESKTOP_VARIANT','Github_run_id','ACTIONS_CACHE_URL','RUNNER_TEMP','GH_TOKEN','SYSTEM_ACCESSTOKEN') {
    $invalid = $profileInput.Clone()
    $invalid.Names += $variable
    Test-ProfileRejection $invalid $variables 'Unexpected CI environment' 'marker'
}
Write-Host 'Profile controls passed (1 accepted, 20 rejected)'

# Use the real dictionary and seed unrelated values as well as known markers.
# Never copy it to output, even on rejection.
$startInfo = [Diagnostics.ProcessStartInfo]::new()
foreach ($key in 'CI','GITHUB_ACTIONS','RUNNER_TEMP','GH_TOKEN','SYSTEM_ACCESSTOKEN','unknown','PATH','USERPROFILE') {
    $startInfo.EnvironmentVariables[$key] = 'inherited'
}
Set-DesktopEnvironment $startInfo $variables.User 'HOST' 'C:\Windows\System32'
$block = $startInfo.EnvironmentVariables
$keys = @(
    'SystemRoot','windir','SystemDrive','ComSpec','OS','PROCESSOR_ARCHITECTURE',
    'USERDOMAIN','COMPUTERNAME','USERNAME','USERPROFILE','HOMEDRIVE','HOMEPATH',
    'APPDATA','LOCALAPPDATA','TEMP','TMP','Path','ProgramData','ProgramFiles','PSModulePath'
)
if ($block.Count -ne $keys.Count -or $block['USERNAME'] -cne $variables.User -or
    $block['USERPROFILE'] -cne $profileInput.Root -or $block['APPDATA'] -cne $profileInput.Roaming -or
    $block['LOCALAPPDATA'] -cne $profileInput.Local -or $block['TEMP'] -cne "$($profileInput.Local)\Temp" -or
    $block['TMP'] -cne $block['TEMP'] -or $block['ComSpec'] -cne 'C:\Windows\System32\cmd.exe' -or
    $block['Path'] -cne 'C:\Windows\System32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0' -or
    $block['PSModulePath'] -cne 'C:\Windows\System32\WindowsPowerShell\v1.0\Modules') {
    throw 'Unexpected environment block'
}
foreach ($key in $keys) {
    if (-not $block[$key] -or $block[$key] -eq 'inherited') { throw 'Incorrect environment field' }
}
function Test-EnvironmentRejection($Name, $Machine, $Directory) {
    try { Set-DesktopEnvironment $startInfo $Name $Machine $Directory } catch {
        if ($_.Exception.Message -ceq 'Invalid desktop environment source') { return }
        throw
    }
    throw 'Accepted invalid desktop environment source'
}
Test-EnvironmentRejection 'runneradmin' 'HOST' 'C:\Windows\System32'
Test-EnvironmentRejection $variables.User 'HOST;PATH' 'C:\Windows\System32'
Test-EnvironmentRejection $variables.User 'HOST' 'C:\Other\System32'
Write-Host 'Environment controls passed (20 fields, 3 rejected)'

$sid = 'S-1-5-21-123-456-789-1010'
$entry = @{ SID=$sid; LocalPath=$profileInput.Root; Special=$false; Status=0 }
Assert-DesktopRegistration @($entry) $sid $variables.User
function Test-RegistrationRejection([object[]] $Rows) {
    try { Assert-DesktopRegistration $Rows $sid $variables.User } catch {
        if ($_.Exception.Message -ceq 'Unexpected registered desktop profile') { return }
        throw
    }
    throw 'Accepted invalid desktop registration'
}
Test-RegistrationRejection @()
Test-RegistrationRejection @($entry,$entry)
foreach ($change in @(
    @{ SID='S-1-5-18' }, @{ LocalPath='C:\Users\other' }, @{ Special=$true },
    @{ Status=1 }, @{ Status=8 }, @{ Status=$null }
)) {
    $row = $entry.Clone()
    foreach ($key in $change.Keys) { $row[$key] = $change[$key] }
    Test-RegistrationRejection @($row)
}
Write-Host 'Registration controls passed (1 accepted, 8 rejected)'

function Test-RegistrationLookup([string] $Case) {
    $fixtureAccount = @{ Name=$variables.User; SID=@{ Value=$sid } }
    function Get-CimInstance($ClassName, $Filter, $ErrorAction) {
        if ($Case -eq 'registration') { throw "Rejected SID $sid" }
        if ($Filter -ne "SID='$sid'" -or $ClassName -ne 'Win32_UserProfile' -or
            $ErrorAction -ne 'Stop') { throw 'Invalid profile query' }
        return $entry
    }
    function Get-Item($LiteralPath, [switch] $Force, $ErrorAction) {
        if ($Case -eq 'path') { throw "Missing $LiteralPath" }
        if ($LiteralPath -ne $entry.LocalPath -or -not $Force -or
            $ErrorAction -ne 'Stop') { throw 'Invalid directory query' }
        $flags = if ($Case -eq 'link') { [IO.FileAttributes]::ReparsePoint } else { 0 }
        return @{ PSIsContainer=($Case -ne 'file'); Attributes=$flags }
    }
    $messages = @()
    try { Confirm-DesktopRegistration $fixtureAccount *>&1 | ForEach-Object { $messages += $_ } } catch {
        if ($Case -ne 'ok' -and -not $messages.Count -and
            $_.Exception.Message -ceq 'Desktop profile validation failed') { return }
        throw 'Profile lookup diagnostic was not closed'
    }
    if ($Case -ne 'ok' -or $messages.Count) { throw 'Unexpected profile lookup output' }
}
foreach ($caseName in 'ok','registration','path','link','file') { Test-RegistrationLookup $caseName }
Write-Host 'Lookup controls passed (1 accepted, 4 rejected)'

# Mock the profile provider, its filesystem view and the wait. No account
# or real profile is created, changed or removed in these controls.
function Test-ProfileCleanup([string] $Case, [string] $Expected, [int] $Requests) {
    $account = @{ Name=$variables.User; SID=@{ Value=$sid } }
    $fixtureSid = $entry.SID
    $trace = @{ query=0; removed=0; pauses=0; evidence=0 }
    function Get-DesktopResidue($Name) {
        if ($Name -cne $variables.User -or -not $trace.removed -or $trace.pauses -ne 90) {
            throw 'Premature diagnostic'
        }
        $trace.evidence++
    }
    function Get-CimInstance($ClassName, $Filter, $ErrorAction) {
        if ($Filter -ne "SID='$fixtureSid'" -or $ClassName -ne 'Win32_UserProfile' -or
            $ErrorAction -ne 'Stop') { throw 'Invalid cleanup lookup' }
        $trace.query++
        if ($Case -eq 'query') { throw 'Provider failed' }
        if ($Case -eq 'absent' -or ($trace.removed -and $Case -ne 'record')) { return }
        $row = $entry.Clone()
        $row.Loaded = $Case -eq 'loaded' -or ($Case -eq 'delayed' -and $trace.query -le 3)
        if ($Case -eq 'special') { $row.Special = $true }
        if ($Case -eq 'foreign') { $row.SID = 'S-1-5-18' }
        if ($Case -eq 'moved') { $row.LocalPath = 'C:\Users\other' }
        if ($Case -eq 'invalid') { $row.Loaded = $null }
        if ($Case -eq 'duplicate') { return $row,$row }
        return $row
    }
    function Test-Path($LiteralPath, $ErrorAction) {
        if ($LiteralPath -ne $entry.LocalPath -or $ErrorAction -ne 'Stop') { throw 'Invalid path check' }
        if ($Case -eq 'denied') { throw 'Path unavailable' }
        if ($Case -eq 'absent') { return $false }
        if ($Case -eq 'directory') { return $true }
        if ($Case -eq 'delayed') { return $trace.query -le 17 }
        if ($Case -eq 'reappeared' -and $trace.removed) { return $trace.query -gt $trace.removed + 1 }
        return -not $trace.removed
    }
    function Get-Item($LiteralPath, [switch] $Force, $ErrorAction) {
        if ($LiteralPath -ne $entry.LocalPath -or -not $Force -or
            $ErrorAction -ne 'Stop') { throw 'Invalid root lookup' }
        $flags = if ($Case -eq 'link') { [IO.FileAttributes]::ReparsePoint } else { 0 }
        return @{ PSIsContainer=($Case -ne 'file'); Attributes=$flags }
    }
    function Remove-CimInstance($InputObject, $ErrorAction) {
        if ($InputObject.Loaded -or $InputObject.Special -or $InputObject.SID -ne $fixtureSid -or
            $InputObject.LocalPath -ne $entry.LocalPath -or $ErrorAction -ne 'Stop' -or
            $trace.removed -or $trace.query -lt 4) { throw 'Unverified removal' }
        $trace.removed = $trace.query
        if ($Case -eq 'removal') { throw 'Removal failed' }
    }
    function Start-Sleep($Milliseconds) {
        $trace.pauses++
        if ($Milliseconds -ne 500 -or $trace.pauses -gt 90) { throw 'Invalid cleanup wait' }
    }
    $outcome = 'pass'
    try { Wait-DesktopProfileRemoval $account } catch { $outcome = $_.Exception.Message }
    if ($trace.evidence -ne [int]($Case -in 'directory','reappeared')) { throw 'Unexpected diagnostic count' }
    if ($outcome -cne $Expected -or [int][bool]$trace.removed -ne $Requests -or
        ($Expected -eq 'pass' -and $trace.query -lt 2)) { throw "Unexpected cleanup result for $Case" }
}
Test-ProfileCleanup 'absent' 'pass' 0
Test-ProfileCleanup 'direct' 'pass' 1
Test-ProfileCleanup 'delayed' 'pass' 1
foreach ($item in 'foreign','moved','special','duplicate','invalid') {
    Test-ProfileCleanup $item 'Unexpected profile identity' 0
}
foreach ($item in 'file','link') { Test-ProfileCleanup $item 'Unexpected profile root' 0 }
Test-ProfileCleanup 'loaded' 'Desktop profile cleanup timed out state=loaded' 0
Test-ProfileCleanup 'record' 'Desktop profile cleanup timed out state=registered' 1
Test-ProfileCleanup 'directory' 'Desktop profile cleanup timed out state=directory' 1
Test-ProfileCleanup 'reappeared' 'Desktop profile cleanup timed out state=directory' 1
Test-ProfileCleanup 'query' 'Provider failed' 0
Test-ProfileCleanup 'denied' 'Path unavailable' 0
Test-ProfileCleanup 'removal' 'Removal failed' 1
Write-Host 'Profile cleanup controls passed (3 accepted, 14 rejected)'

# A failed cleanup can expose only category counts, even for untrusted names.
function Test-DesktopResidue([string] $Case, [string] $Expected, [int] $Lookups) {
    $trace = @{ reads=0; items=0 }
    $root = 'C:\Users\YLTest0123456789ab'
    function Get-Item($LiteralPath, [switch] $Force, $ErrorAction) {
        $trace.reads++
        if (-not $Force -or $ErrorAction -ne 'Stop') { throw 'Wrong lookup' }
        if ($Case -eq 'denied') { throw 'private provider error' }
        $flags = [IO.FileAttributes]::Directory
        if (($Case -eq 'parent-link' -and $LiteralPath -eq 'C:\Users') -or
            ($Case -eq 'root-link' -and $LiteralPath -eq $root)) {
            $flags = $flags -bor [IO.FileAttributes]::ReparsePoint
        }
        if ($Case -eq 'file') { $flags = [IO.FileAttributes]::Normal }
        $item = [pscustomobject]@{ FullName=$LiteralPath; Attributes=$flags }
        $item | Add-Member ScriptMethod EnumerateFileSystemInfos {
            $trace.items++
            if ($Case -in 'cache-pair','cache-links') {
                if ($this.FullName -eq $root) { return @{ Name='AppData'; Attributes=16 } }
                if ($this.FullName -eq "$root\AppData") { return @{ Name='Local'; Attributes=16 } }
                if ($this.FullName -eq "$root\AppData\Local") { return @{ Name='Microsoft'; Attributes=16 } }
                if ($this.FullName -eq "$root\AppData\Local\Microsoft") { return @{ Name='Windows'; Attributes=16 } }
                if ($this.FullName -ne "$root\AppData\Local\Microsoft\Windows") { throw 'Unexpected path' }
                $marker = if ($Case -eq 'cache-links') { 1024 } else { 0 }
                @{ Name='WebCache'; Attributes=(16 -bor $marker) }
                @{ Name='WebCacheLock.dat'; Attributes=(128 -bor $marker) }
                return
            }
            if ($this.FullName -eq $root) {
                if ($Case -eq 'empty') { return }
                if ($Case -eq 'many') {
                    1..69 | ForEach-Object { @{ Name="personal$_"; Attributes=128 } }
                    return
                }
                @{ Name='secret.dat'; Attributes=128 }
                if ($Case -eq 'duplicate') { @{ Name='appdata'; Attributes=16 } }
                @{ Name='private folder'; Attributes=16 }
                @{ Name='AppData'; Attributes=$(if ($Case -eq 'child-link') { 1040 } else { 16 }) }
            } elseif ($this.FullName -eq "$root\AppData") {
                @{ Name="private-random"; Attributes=128 }
            } else { throw 'Unexpected traversal' }
        }
        return $item
    }
    $name = if ($Case -eq 'unsafe') { 'YLTest..\bad' } else { 'YLTest0123456789ab' }
    $lines = @(Get-DesktopResidue $name)
    if (($lines -join '|') -cne $Expected -or $trace.reads -ne $Lookups) {
        throw "Unexpected residue summary for $Case"
    }
}
Test-DesktopResidue 'unsafe' 'unavailable' 0
Test-DesktopResidue 'denied' 'unavailable' 1
Test-DesktopResidue 'file' 'unavailable' 1
Test-DesktopResidue 'parent-link' 'unavailable' 1
Test-DesktopResidue 'root-link' 'unavailable' 2
Test-DesktopResidue 'duplicate' 'unavailable' 2
Test-DesktopResidue 'child-link' 'root f=1 d=1 l=1 capped=0' 2
Test-DesktopResidue 'empty' 'root f=0 d=0 l=0 capped=0' 2
Test-DesktopResidue 'many' 'root f=64 d=0 l=0 capped=1' 2
Test-DesktopResidue 'nested' 'root f=1 d=2 l=0 capped=0|data f=1 d=0 l=0 capped=0' 3
Write-Host 'Residue controls passed (10 bounded, no private output)'
$branch = ('root','data','local','system' | ForEach-Object { "$_ f=0 d=1 l=0 capped=0" }) -join '|'
Test-DesktopResidue 'cache-pair' "$branch|windows f=1 d=1 l=0 capped=0|cache lock=1 dir=1" 6
Test-DesktopResidue 'cache-links' "$branch|windows f=0 d=0 l=2 capped=0|cache lock=0 dir=0" 6
Write-Host 'Cache categories passed (pair and links)'

# No scheduler or WMI invocation in these controls.
function Test-DesktopCache([string] $Case, [string] $Expected) {
    $created = [DateTime]::UtcNow.AddSeconds(-5)
    $sid = 'S-1-5-21-1-2-3-1500'
    $account = @{ SID=@{ Value=$sid } }
    $before = @()
    $instance = @{ Path='\Microsoft\Windows\Wininet\CacheTask'; Engine=126; Key=[guid]::NewGuid() }
    $current = @($instance)
    $worker = @{ ProcessId=126; CreationDate=$created.AddSeconds(1); SessionId=2; ExecutablePath='C:\Windows\System32\taskhostw.exe' }
    $identity = @{ ReturnValue=0; Sid=$sid }
    switch ($Case) {
        'no-task' { $current = @() }
        'foreign' { $identity.Sid += '1' }
        'shared' { $current += @{ Path='\Other'; Engine=126; Key=[guid]::NewGuid() } }
        'hidden' { $identity.ReturnValue = 2 }
        'session' { $worker.SessionId++ }
        'started' { $worker.CreationDate = $created.AddSeconds(-1) }
        'same-id' { $before = @($instance.Clone()); $before[0].Engine = 125 }
        'same-engine' { $before = @($instance.Clone()); $before[0].Key = [guid]::NewGuid() }
        'multiple' { $current += $instance.Clone() }
        'wrong' { $worker.ExecutablePath = 'C:\Other\taskhostw.exe' }
        'zero' { $instance.Key = [guid]::Empty }
        'denied' { }
        'url' { $instance.Path += '-copy' }
        'nil' { $worker = $null }
    }
    function Get-DesktopTaskSnapshot {
        if ($Case -eq 'denied') { throw 'private data' }
        return $current
    }
    function Get-CimInstance($ClassName,$Filter,$ErrorAction,$OperationTimeoutSec) {
        if ($ClassName -cne 'Win32_Process' -or $Filter -cne 'ProcessId=126' -or
            $ErrorAction -cne 'Stop' -or $OperationTimeoutSec -ne 3) { throw 'Invalid process query' }
        return $worker
    }
    function Invoke-CimMethod($InputObject,$MethodName,$ErrorAction,$OperationTimeoutSec) {
        if ($InputObject.ProcessId -ne 126 -or $MethodName -cne 'GetOwnerSid' -or
            $ErrorAction -cne 'Stop' -or $OperationTimeoutSec -ne 3) { throw 'Invalid owner query' }
        return $identity
    }
    $result = @(Get-DesktopCacheState $account 2 $created $before)
    if ($result.Count -ne 1 -or $result[0] -cne $Expected) { throw "Unexpected task observation for $Case" }
}
Test-DesktopCache 'fresh' 'dedicated'
Test-DesktopCache 'shared' 'shared'
Test-DesktopCache 'hidden' 'unknown'
Test-DesktopCache 'denied' 'unknown'
Test-DesktopCache 'nil' 'unknown'
Test-DesktopCache 'multiple' 'ambiguous'
Test-DesktopCache 'zero' 'unknown'
Test-DesktopCache 'wrong' 'unexpected'
foreach ($kind in 'no-task','url','foreign','session','started','same-id','same-engine') {
    Test-DesktopCache $kind 'absent'
}
function Test-DesktopDrain([string[]] $Readings, [int] $Expected) {
    $record = @{ reads=0; ticks=0 }
    function Get-DesktopCacheState {
        $index = $record.reads++
        return $Readings[[math]::Min($index, $Readings.Length - 1)]
    }
    function Start-Sleep([int] $Seconds) { $record.ticks += $Seconds }
    Wait-DesktopCache @{} 2 ([DateTime]::UtcNow) @() 6>$null
    if ($record.reads -ne $Expected -or $record.ticks -gt 120) { throw 'Unexpected drain budget' }
}
Test-DesktopDrain @('absent') 1
Test-DesktopDrain @('unknown') 1
Test-DesktopDrain @('dedicated','absent') 2
Test-DesktopDrain @('shared') 5
Write-Host 'Cache controls passed (read only)'

# The handle source is synthetic. Controls never inspect an actual host.
function Test-DesktopHolder([string] $Case, [string] $Expected) {
    $now = [datetime]::UtcNow.AddMinutes(-1)
    $account = @{ SID=@{ Value='S-1-5-21-5-7-11-1008' } }
    $holder = @{ Id=41; Stamp=$now.ToFileTimeUtc() }
    $observed = @($holder)
    if ($Case -eq 'free') { $observed = @() }
    if ($Case -eq 'multiple') { $observed += $holder }
    if ($Case -eq 'stale') { $holder.Stamp++ }
    $since = if ($Case -eq 'early') { $now.AddSeconds(1) } else { $now.AddSeconds(-10) }
    $metrics = @{ probes=0 }
    function Get-Process($Id, $ErrorAction) {
        if ($Id -ne 41 -or $ErrorAction -ne 'Stop') { throw 'Unexpected PID' }
        $metrics.probes++
        if ($Case -eq 'vanished') { throw 'Untrusted lookup message' }
        $start = if ($Case -eq 'reused' -and $metrics.probes -gt 1) { $now.AddTicks(1) } else { $now }
        @{ Id=$Id; StartTime=$start; SessionId=2 }
    }
    function Get-CimInstance($ClassName, $Filter, $ErrorAction, $OperationTimeoutSec) {
        if ($ClassName -ne 'Win32_Process' -or $Filter -ne 'ProcessId=41' -or
            $OperationTimeoutSec -ne 3 -or $ErrorAction -ne 'Stop') { throw 'Unexpected query' }
        $path = if ($Case -eq 'other') { 'C:\private\taskhostw.exe' } else { 'C:\Windows\System32\taskhostw.exe' }
        $sid = if ($Case -eq 'session') { 0 } else { 2 }
        @{ ProcessId=41; ExecutablePath=$path; SessionId=$sid }
    }
    function Invoke-CimMethod($InputObject, $MethodName, $ErrorAction, $OperationTimeoutSec) {
        if ($InputObject.ProcessId -ne 41 -or $MethodName -ne 'GetOwnerSid' -or
            $OperationTimeoutSec -ne 3 -or $ErrorAction -ne 'Stop') { throw 'Unexpected owner query' }
        if ($Case -eq 'denied') { return @{ ReturnValue=2; Sid=$null } }
        $id = if ($Case -eq 'foreign') { 'S-1-5-21-5-7-11-9999' } else { $account.SID.Value }
        @{ ReturnValue=0; Sid=$id }
    }
    $result = @(Get-DesktopHolderState $observed $account 2 $since)
    if ($result.Count -ne 1 -or $result[0] -cne $Expected) { throw "Unexpected holder category for $Case" }
}
Test-DesktopHolder 'normal' 'user-task'
Test-DesktopHolder 'other' 'user-other'
Test-DesktopHolder 'session' 'other-session'
Test-DesktopHolder 'foreign' 'foreign'
Test-DesktopHolder 'multiple' 'multiple'
Test-DesktopHolder 'free' 'free'
Test-DesktopHolder 'early' 'older'
foreach ($kind in 'stale','reused','vanished','denied') { Test-DesktopHolder $kind 'unknown' }

function Test-CacheQuery([string] $Case, [int] $Expected, [int] $Delay) {
    $metrics = @{ reads=0; delay=0; closes=0 }
    function Start-Sleep([int] $Seconds) { $metrics.delay += $Seconds }
    function New-DesktopCacheQuery($Name) {
        $stub = [pscustomobject]@{}
        $stub | Add-Member ScriptMethod Register {
            if ($Case -eq 'registration') { throw 'Private registration failure' }
        }
        $stub | Add-Member ScriptMethod Read {
            $metrics.reads++
            if ($Case -eq 'denied') { throw 'Untrusted error' }
            return @()
        }
        $stub | Add-Member ScriptMethod Close {
            $metrics.closes++
            if ($Case -eq 'close') { throw 'Private error' }
        }
        return $stub
    }
    function Get-DesktopHolderState {
        if ($Case -eq 'busy') { return 'user-task' }
        if ($Case -eq 'drain' -and $metrics.reads -eq 1) { return 'user-other' }
        return 'free'
    }
    $failed = $false
    try { Wait-DesktopCacheFile @{ Name='YLTest0123456789ab' } 2 ([datetime]::UtcNow) 6>$null }
    catch {
        if ($_.Exception.Message -cne 'Cache query did not close') { throw }
        $failed = $true
    }
    if ($metrics.reads -ne $Expected -or $metrics.delay -ne $Delay -or $metrics.closes -ne 1 -or
        $failed -ne ($Case -eq 'close')) { throw "Unexpected query lifetime for $Case" }
}
Test-CacheQuery 'registration' 0 0
Test-CacheQuery 'free' 1 0
Test-CacheQuery 'denied' 1 0
Test-CacheQuery 'close' 1 0
Test-CacheQuery 'drain' 2 3
Test-CacheQuery 'busy' 7 330
Write-Host 'Cache owner controls passed (observations only)'

$value = New-DesktopSecret
try {
    if ($value -isnot [Security.SecureString] -or $value.Length -ne 48 -or -not $value.IsReadOnly()) {
        throw 'Unexpected ephemeral secret'
    }
} finally { $value.Dispose() }

$frame = '{"widthDip":800,"heightDip":560,"colors":32,"samples":22200,"nonModal":222,"sha256":"' + ('a' * 64) + '"}'
$lines = @('control', "Frame pid=42 window=96 elapsed_ms=85000 $frame",
           "Frame pid=42 window=96 elapsed_ms=90000 $frame", 'WM_CLOSE pid=42 exit=0 close_ms=8000')
$limits = @{ MaximumClose=8000; MinimumInterval=5000; MaximumElapsed=90000; RequiredColors=32; RequiredPercent=1 }
if ((Confirm-DesktopFrames $lines 42 @limits) -ne 8000) { throw 'Boundary control failed' }
function Confirm-Rejection([int] $Index, [string] $From, [string] $To) {
    $modified = $lines.Clone()
    $modified[$Index] = $modified[$Index].Replace($From, $To)
    if ($modified[$Index] -ceq $lines[$Index]) { throw 'Unchanged rejection control' }
    try { Confirm-DesktopFrames $modified 42 @limits } catch { return }
    throw "Accepted invalid desktop output at $Index"
}
Confirm-Rejection 1 'pid=42' 'pid=43'
Confirm-Rejection 2 'window=96' 'window=97'
Confirm-Rejection 2 '90000' '89999'
Confirm-Rejection 2 '90000' '90001'
Confirm-Rejection 1 '"widthDip":800,' ''
Confirm-Rejection 2 '"widthDip":800' '"widthDip":799'
Confirm-Rejection 1 '"heightDip":560' '"heightDip":559'
Confirm-Rejection 2 '"colors":32' '"colors":31'
Confirm-Rejection 1 '"colors":32' '"colors":224'
Confirm-Rejection 1 '"colors":32' '"colors":"32"'
Confirm-Rejection 2 '"colors":32' '"colors":32,"colors":32'
Confirm-Rejection 1 '"nonModal":222' '"nonModal":221'
Confirm-Rejection 2 '"nonModal":222' '"nonModal":22200'
Confirm-Rejection 2 '"samples":22200' '"samples":999'
Confirm-Rejection 2 '"samples":22200' '"samples":2147483648'
Confirm-Rejection 2 '"samples":22200' '"samples":null'
Confirm-Rejection 1 $frame ('{"samples":1200,"sha256":"' + ('a' * 64) + '"}')
Confirm-Rejection 1 'aaaa' 'gggg'
Confirm-Rejection 2 'Frame' '::error::Frame'
Confirm-Rejection 3 'pid=42' 'pid=41'
Confirm-Rejection 3 'exit=0' 'exit=1'
Confirm-Rejection 3 '8000' '8001'
Write-Host 'User fixture controls passed (2 accepted, 22 rejected)'

# Windows PowerShell can return a process attached by ID. Its exit status
# becomes unavailable if the first handle is requested after the process exits.
function Test-DesktopProbe(
    $HandleValue, $Result, [string] $Failure,
    [string] $Transcript = "Standard desktop session=21 phase=probe`r`n",
    [string] $Diagnostic = '', [switch] $HoldOpen
) {
    $stageDir = $PSScriptRoot
    $Variant = 'portable'
    $session = 21
    $deadline = 90
    $account = @{ SID = @{ Value = 'test' } }
    $child = [PSCustomObject]@{
        Value = $HandleValue
        Result = $Result
        Pinned = $false
        Finished = $false
        Disposed = $false
        StandardInput = [IO.StringWriter]::new()
        StandardOutput = [IO.StringReader]::new($Transcript)
        StandardError = [IO.StringReader]::new($Diagnostic)
    }
    if ($HoldOpen) {
        $child.StandardOutput = [PSCustomObject]@{}
        $child.StandardOutput | Add-Member ScriptMethod Dispose {}
        $child.StandardOutput | Add-Member ScriptMethod ReadBlockAsync {
            return [Threading.Tasks.TaskCompletionSource[int]]::new().Task
        }
        $deadline = -29.8
    }
    $child | Add-Member ScriptProperty Handle {
        if (-not $this.Finished) { $this.Pinned = $true }
        $this.Value
    }
    $child | Add-Member ScriptMethod WaitForExit {
        if ($args.Count -ne 1 -or $args[0] -le 0) { throw 'Unbounded observer wait' }
        $this.Finished = $true
        return $true
    }
    $child | Add-Member ScriptProperty ExitCode {
        if ($this.Finished -and $this.Pinned) { return $this.Result }
        return $null
    }
    $child | Add-Member ScriptMethod Dispose { $this.Disposed = $true }
    function Start-Process { throw 'Unexpected launch in a fixture test' }
    function Start-DesktopObserver { return $child }
    try {
        Invoke-DesktopUser probe ([PSCredential]::Empty) $account 6>$null
    } catch {
        if ($Failure -and $_.Exception.Message -ceq $Failure) { return }
        throw
    } finally {
        if (-not $child.Disposed) { throw 'Observer was not disposed' }
    }
    if ($Failure -or -not $child.Pinned -or -not $child.Finished) { throw 'Unexpected observer acceptance' }
    try { $child.StandardInput.Write('x') } catch { return }
    throw 'Observer stdin remained open'
}
$valid = [IntPtr]::new(42)
Test-DesktopProbe $valid 0 ''
Test-DesktopProbe $null 0 'Desktop observer handle unavailable'
Test-DesktopProbe ([IntPtr]::Zero) 0 'Desktop observer handle unavailable'
Test-DesktopProbe ([IntPtr]::new(-1)) 0 'Desktop observer handle unavailable'
Test-DesktopProbe $valid $null 'Desktop observer exit code unavailable'
Test-DesktopProbe $valid '0' 'Desktop observer exit code unavailable'
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed'
Write-Host 'Observer lifetime controls passed (1 accepted, 6 rejected)'
Test-DesktopProbe $valid 0 '' "Standard desktop session=21 phase=probe`n"
Test-DesktopProbe $valid 0 'Desktop observer timed out' -HoldOpen
Test-DesktopProbe $valid 0 'Desktop observer output exceeded limit' ('X' * 4097)
Test-DesktopProbe $valid 0 'Desktop observer output exceeded limit' -Diagnostic ('X' * 1025)
Test-DesktopProbe $valid 0 'Unexpected desktop observer diagnostics' -Diagnostic 'private'
Test-DesktopProbe $valid 0 'Missing standard desktop control' 'Standard desktop session=22 phase=probe'
Test-DesktopProbe $valid 0 'Unexpected probe output' "Standard desktop session=21 phase=probe`r`n`r`n"
Test-DesktopProbe $valid (-65536) 'Standard desktop probe failed code=-65536 unattributed' '' 'private'
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 desktop' 'Rejected phase=desktop'
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed' 'Rejected phase=private'
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed' "Rejected phase=desktop`n::error::private"
Write-Host 'Observer stream controls passed (1 accepted, 10 rejected)'
foreach ($code in 'profile-source','known-folders','environment','marker','domain','computer','user','login','drive','stage','root','profile','roaming','appdata','local','localdata','existing-settings','temporary') {
    Test-DesktopProbe $valid 1 "Standard desktop probe failed code=1 $code" "Rejected phase=$code"
}
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed' 'Rejected phase=profile-private'
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed' 'Rejected phase=profile private'
Write-Host 'Profile status controls passed (18 fixed, 2 unattributed)'
foreach ($code in 'observer-digest','observer-load','observer-path','token-read','token-query','token-denied','token-size','token-type','token-elevation','token-default-elevation','token-level') {
    Test-DesktopProbe $valid 1 "Standard desktop probe failed code=1 $code" "Rejected phase=$code"
}
Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 unattributed' 'Rejected phase=token-read-private'
$library = [PSObject].Assembly.Location
$expected = (Get-FileHash -LiteralPath $library -Algorithm SHA256).Hash
Assert-ObserverDigest $library $expected
foreach ($bad in ('0' * 64),$expected.Substring(1),($expected + '0')) {
    try { Assert-ObserverDigest $library $bad } catch {
        if ($_.Exception.Message -ceq 'Observer digest mismatch') { continue }
        throw
    }
    throw 'Invalid observer binding accepted'
}
$errors = @{
    'Cannot read the test process privilege level' = 'token-read'
    'Token elevation query failed' = 'token-query'
    'Token elevation read denied' = 'token-denied'
    'Token elevation length mismatch' = 'token-size'
    'A default, unsplit application token is required' = 'token-type'
    'Nonzero elevation on a default medium token' = 'token-default-elevation'
    'Elevated application context' = 'token-elevation'
    'A medium-integrity application context is required' = 'token-level'
    'private' = 'integrity'
}
foreach ($message in $errors.Keys) {
    $reason = 'integrity'
    $inner = [InvalidOperationException]::new($message)
    Set-IntegrityFailure ([Exception]::new('outer', $inner)) ([ref]$reason)
    if ($reason -cne $errors[$message]) { throw 'Unexpected token diagnostic' }
}
Write-Host 'Observer assembly controls passed (1 accepted, 3 rejected, 9 mapped)'

$notes = @(
    'open=ok elevation=nonzero type=default integrity=medium owner=match groups=admin',
    'open=ok elevation=zero type=error5 integrity=unknown owner=unknown groups=unknown',
    'open=ok elevation=error122 type=unknown integrity=unknown owner=unknown groups=unknown',
    'open=ok elevation=length3 type=unknown integrity=unknown owner=unknown groups=unknown',
    'open=ok elevation=error317 type=unknown integrity=unknown owner=unknown groups=unknown'
)
foreach ($note in $notes) {
    Test-DesktopProbe $valid 1 "Standard desktop probe failed code=1 token-query $note" "Token $note`nRejected phase=token-query"
}
foreach ($bad in ($notes[0] + ' extra'),($notes[0] + "`nprivate"),($notes[1] -replace 'zero','evil'),
    ($notes[1] -replace 'error5','error12345678901'),($notes[0] -replace 'groups=admin','groups=S-1-5-32-544')) {
    Test-DesktopProbe $valid 1 'Standard desktop probe failed code=1 token-query' "Token $bad`nRejected phase=token-query"
}
Write-Host 'Closed token observations passed (5 retained, 5 redacted)'
