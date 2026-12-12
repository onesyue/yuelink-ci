# Offline controls for the CIM property names and numeric firewall values.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\scripts\windows-desktop-firewall.ps1"

$exe = 'D:\desktop\YueLink.exe'
$filter = @{ Program = $exe.ToLowerInvariant() }
$cim = @{
    Enabled = @{ Value = [uint16]1 }
    Action = @{ Value = [uint16]4 }
    Profiles = @{ Value = [uint16]4 }
    Direction = @{ Value = [uint16]1 }
    EnforcementStatus = @{ Value = [uint16[]]@(1) }
}
$rule = @{ CimInstanceProperties = $cim }
$public = @{ NetworkCategory = 'Public' }
$domain = @{ NetworkCategory = 'DomainAuthenticated' }
$private = @{ NetworkCategory = 'Private' }
$active = @(Get-DesktopProfiles @($domain, $public, $public))
if (($active -join ',') -ne 'Domain,Public') { throw 'Incorrect active profiles' }
if ((Get-DesktopProfiles @($private)) -ne 'Private') { throw 'Missing private profile' }
try {
    Get-DesktopProfiles @()
    throw 'Empty network list accepted'
} catch {
    if ($_.Exception.Message -ne 'Missing active network profile') { throw }
}
try {
    Get-DesktopProfiles @($public, @{ NetworkCategory = 'Other' })
    throw 'Unknown network accepted'
} catch {
    if ($_.Exception.Message -ne 'Unknown active network profile') { throw }
}
Assert-DesktopBlock $rule $filter Inbound $exe Public $active
$cim.Direction.Value = [uint16]2
Assert-DesktopBlock $rule $filter Outbound $exe Public $active
$cim.Profiles.Value = [uint16]1
Assert-DesktopBlock $rule $filter Outbound $exe Domain $active
$cim.Profiles.Value = [uint16]2
$cim.EnforcementStatus.Value = [uint16[]]@(5)
Assert-DesktopBlock $rule $filter Outbound $exe Private $active
$cim.Profiles.Value = [uint16]4
$cim.EnforcementStatus.Value = [uint16[]]@(1)

function Expect-Rejection([string] $Field, $Value) {
    $saved = $cim[$Field].Value
    try {
        $cim[$Field].Value = $Value
        Assert-DesktopBlock $rule $filter Outbound $exe Public $active
    } catch {
        if ($_.Exception.Message -notlike "*Outbound $Field=*") { throw }
        return
    } finally {
        $cim[$Field].Value = $saved
    }
    throw "Invalid $Field was accepted"
}
Expect-Rejection 'Enabled' ([uint16]2)
Expect-Rejection 'Action' ([uint16]2)
Expect-Rejection 'Profiles' ([uint16]1)
Expect-Rejection 'Profiles' ([uint16]0)
Expect-Rejection 'Direction' ([uint16]1)
Expect-Rejection 'EnforcementStatus' ([uint16[]]@())
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(11))
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(1, 11))
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(5, 1))
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(5))
Expect-Rejection 'EnforcementStatus' 'Full'
Expect-Rejection 'Profiles' $null
try {
    Assert-DesktopBlock $rule $filter Outbound "$exe.other" Public $active
    throw 'Wrong application was accepted'
} catch {
    if ($_.Exception.Message -notlike '*Outbound program mismatch*') { throw }
}
try {
    Assert-DesktopBlock $rule $filter Outbound $exe Public @('Private')
    throw 'Inactive profile reported full enforcement'
} catch {
    if ($_.Exception.Message -notlike '*Outbound EnforcementStatus=1 expected=5*') { throw }
}
Write-Host 'Firewall controls passed (6 accepted, 16 rejected)'
