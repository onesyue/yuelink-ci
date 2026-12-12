# Offline controls for the CIM property names and numeric firewall values.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\scripts\windows-desktop-firewall.ps1"

$exe = 'D:\desktop\YueLink.exe'
$filter = @{ Program = $exe.ToLowerInvariant() }
$cim = @{
    Enabled = @{ Value = [uint16]1 }
    Action = @{ Value = [uint16]4 }
    Profiles = @{ Value = [uint16]0 }
    Direction = @{ Value = [uint16]1 }
    EnforcementStatus = @{ Value = [uint16[]]@(1) }
}
$rule = @{ CimInstanceProperties = $cim }
Assert-DesktopBlock $rule $filter Inbound $exe
$cim.Direction.Value = [uint16]2
Assert-DesktopBlock $rule $filter Outbound $exe

function Expect-Rejection([string] $Field, $Value) {
    $saved = $cim[$Field].Value
    try {
        $cim[$Field].Value = $Value
        Assert-DesktopBlock $rule $filter Outbound $exe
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
Expect-Rejection 'Direction' ([uint16]1)
Expect-Rejection 'EnforcementStatus' ([uint16[]]@())
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(11))
Expect-Rejection 'EnforcementStatus' ([uint16[]]@(1, 11))
Expect-Rejection 'EnforcementStatus' 'Full'
Expect-Rejection 'Profiles' $null
try {
    Assert-DesktopBlock $rule $filter Outbound "$exe.other"
    throw 'Wrong application was accepted'
} catch {
    if ($_.Exception.Message -notlike '*Outbound program mismatch*') { throw }
}
Write-Host 'Firewall controls passed (2 accepted, 10 rejected)'
