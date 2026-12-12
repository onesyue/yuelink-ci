# Compare the token identity, Windows known folders and profile environment
# before the observer writes settings. Never log an environment value.
function Assert-DesktopProfile(
    [string] $Login, [string] $Machine, [string] $Stage, [string] $Root,
    [string] $Roaming, [string] $Local, [string[]] $Names, [hashtable] $Variables
) {
    if ($Names -match '^(ACTIONS_|GITHUB_|RUNNER_|GH_TOKEN|SYSTEM_ACCESSTOKEN|CI$|DESKTOP_VARIANT$)') {
        throw 'Unexpected CI environment'
    }
    $name = $Variables.User
    $drive = $Variables.Drive
    if (-not $Machine -or $Machine -ne $Variables.Domain -or $Machine -ne $Variables.Computer -or
        $name -cnotmatch '^YLTest[0-9a-f]{12}$' -or $Login -ne "$Machine\$name" -or
        $drive -notmatch '^[a-z]:$' -or $Stage -ne "$drive\Program Files\$name" -or
        $Root -ne "$drive\Users\$name" -or $Root -ne $Variables.Profile -or
        $Roaming -ne "$Root\AppData\Roaming" -or $Roaming -ne $Variables.Roaming -or
        $Local -ne "$Root\AppData\Local" -or $Local -ne $Variables.Local) {
        throw 'Unexpected desktop profile'
    }
}
