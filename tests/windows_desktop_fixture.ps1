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
