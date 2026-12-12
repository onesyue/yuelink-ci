# Exercise the real output reader without creating accounts or starting a program.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\..\scripts\windows-desktop-fixture.ps1"

$value = New-DesktopSecret
try {
    if ($value -isnot [Security.SecureString] -or $value.Length -ne 48 -or -not $value.IsReadOnly()) {
        throw 'Unexpected ephemeral secret'
    }
} finally { $value.Dispose() }

$frame = '{"samples":1200,"sha256":"' + ('a' * 64) + '"}'
$lines = @('control', "Frame pid=42 window=96 elapsed_ms=100 $frame",
           "Frame pid=42 window=96 elapsed_ms=5100 $frame", 'WM_CLOSE pid=42 exit=0 close_ms=8000')
if ((Confirm-DesktopFrames $lines 42 8000 5000) -ne 8000) { throw 'Boundary control failed' }
function Confirm-Rejection([int] $Index, [string] $From, [string] $To) {
    $modified = $lines.Clone()
    $modified[$Index] = $modified[$Index].Replace($From, $To)
    try { Confirm-DesktopFrames $modified 42 8000 5000 } catch { return }
    throw "Accepted invalid desktop output at $Index"
}
Confirm-Rejection 1 'pid=42' 'pid=43'
Confirm-Rejection 2 'window=96' 'window=97'
Confirm-Rejection 2 '5100' '5099'
Confirm-Rejection 2 '1200' '999'
Confirm-Rejection 1 'aaaa' 'gggg'
Confirm-Rejection 2 'Frame' '::error::Frame'
Confirm-Rejection 3 'pid=42' 'pid=41'
Confirm-Rejection 3 'exit=0' 'exit=1'
Confirm-Rejection 3 '8000' '8001'
Write-Host 'User fixture controls passed (2 accepted, 9 rejected)'
