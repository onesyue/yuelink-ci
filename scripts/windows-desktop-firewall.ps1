# Decode the ActiveStore CIM values, independent of the shell's display formatter.
# https://learn.microsoft.com/windows/win32/fwp/wmi/wfascimprov/msft-netfirewallrule
function Get-DesktopProfiles {
    param([object[]] $Connections)
    if (-not $Connections) { throw 'Missing active network profile' }
    $names = foreach ($connection in $Connections) {
        switch ([string]$connection.NetworkCategory) {
            'DomainAuthenticated' { 'Domain' }
            'Private' { 'Private' }
            'Public' { 'Public' }
            default { throw 'Unknown active network profile' }
        }
    }
    $names | Sort-Object -Unique
}

function Assert-DesktopBlock {
    param(
        [Parameter(Mandatory)] $Rule,
        [Parameter(Mandatory)] $Filter,
        [Parameter(Mandatory)][ValidateSet('Inbound','Outbound')][string] $Direction,
        [Parameter(Mandatory)][string] $Program,
        [Parameter(Mandatory)][ValidateSet('Domain','Private','Public')][string] $Profile,
        [Parameter(Mandatory)][ValidateSet('Domain','Private','Public')][string[]] $ActiveProfiles
    )
    $fields = $Rule.CimInstanceProperties
    $bits = @{ Domain = 1; Private = 2; Public = 4 }
    $expected = @{ Enabled = 1; Action = 4; Profiles = $bits[$Profile]; Direction = 1 }
    if ($Direction -eq 'Outbound') { $expected.Direction = 2 }
    foreach ($key in $expected.Keys) {
        $value = $fields[$key].Value
        if ($value -isnot [uint16] -or $value -ne $expected[$key]) {
            throw "Missing application firewall coverage ($Profile $Direction $key=$value)"
        }
    }
    # An Any rule can report Full and InactiveProfile together. With one rule
    # per profile we can require exactly the state of the matching connection.
    $status = @($fields['EnforcementStatus'].Value)
    $required = if ($ActiveProfiles -contains $Profile) { 1 } else { 5 }
    if ($status.Count -ne 1 -or $status[0] -isnot [uint16] -or $status[0] -ne $required) {
        throw "Missing application firewall coverage ($Profile $Direction EnforcementStatus=$($status -join ',') expected=$required)"
    }
    if ($Filter.Program -isnot [string] -or
        -not [string]::Equals($Filter.Program, $Program, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Missing application firewall coverage ($Direction program mismatch)"
    }
}
