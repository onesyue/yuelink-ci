# Compare the token identity, Windows known folders and profile environment
# before the observer writes settings. Never log an environment value.
function Assert-DesktopProfile(
    [string] $Login, [string] $Machine, [string] $Stage, [string] $Root,
    [string] $Roaming, [string] $Local, [string[]] $Names, [hashtable] $Variables,
    [ref] $Failure
) {
    if ($Names -match '^(ACTIONS_|GITHUB_|RUNNER_|GH_TOKEN|SYSTEM_ACCESSTOKEN|CI$|DESKTOP_VARIANT$)') {
        $Failure.Value = 'marker'
        throw 'Unexpected CI environment'
    }
    $name = $Variables.User
    $drive = $Variables.Drive
    if (-not $Machine -or $Machine -ne $Variables.Domain) {
        $Failure.Value = 'domain'
    } elseif ($Machine -ne $Variables.Computer) {
        $Failure.Value = 'computer'
    } elseif ($name -cnotmatch '^YLTest[0-9a-f]{12}$') {
        $Failure.Value = 'user'
    } elseif ($Login -ne "$Machine\$name") {
        $Failure.Value = 'login'
    } elseif ($drive -notmatch '^[a-z]:$') {
        $Failure.Value = 'drive'
    } elseif ($Stage -ne "$drive\Program Files\$name") {
        $Failure.Value = 'stage'
    } elseif ($Root -ne "$drive\Users\$name") {
        $Failure.Value = 'root'
    } elseif ($Root -ne $Variables.Profile) {
        $Failure.Value = 'profile'
    } elseif ($Roaming -ne "$Root\AppData\Roaming") {
        $Failure.Value = 'roaming'
    } elseif ($Roaming -ne $Variables.Roaming) {
        $Failure.Value = 'appdata'
    } elseif ($Local -ne "$Root\AppData\Local") {
        $Failure.Value = 'local'
    } elseif ($Local -ne $Variables.Local) {
        $Failure.Value = 'localdata'
    } else {
        return
    }
    throw 'Unexpected desktop profile'
}
