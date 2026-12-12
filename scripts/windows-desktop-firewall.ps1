# Decode the ActiveStore CIM values, independent of the shell's display formatter.
# https://learn.microsoft.com/windows/win32/fwp/wmi/wfascimprov/msft-netfirewallrule
function Assert-DesktopBlock {
    param(
        [Parameter(Mandatory)] $Rule,
        [Parameter(Mandatory)] $Filter,
        [Parameter(Mandatory)][ValidateSet('Inbound','Outbound')][string] $Direction,
        [Parameter(Mandatory)][string] $Program
    )
    $fields = $Rule.CimInstanceProperties
    $expected = @{ Enabled = 1; Action = 4; Profiles = 0; Direction = 1 }
    if ($Direction -eq 'Outbound') { $expected.Direction = 2 }
    foreach ($key in $expected.Keys) {
        $value = $fields[$key].Value
        if ($value -isnot [uint16] -or $value -ne $expected[$key]) {
            throw "Missing application firewall coverage ($Direction $key=$value)"
        }
    }
    # Full is the single value 1. Inactive, unresolved and mixed states all fail.
    $status = @($fields['EnforcementStatus'].Value)
    if ($status.Count -ne 1 -or $status[0] -isnot [uint16] -or $status[0] -ne 1) {
        throw "Missing application firewall coverage ($Direction EnforcementStatus=$($status -join ','))"
    }
    if ($Filter.Program -isnot [string] -or
        -not [string]::Equals($Filter.Program, $Program, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Missing application firewall coverage ($Direction program mismatch)"
    }
}
