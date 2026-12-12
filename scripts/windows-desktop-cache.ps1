# Some Windows logons retain a per-user cache worker after the observer
# exits. Never control a task. Observe only the instance created by this logon
# and give it a bounded opportunity to drain before profile removal.
function Get-DesktopTaskSnapshot {
    $service = New-Object -ComObject Schedule.Service -ErrorAction Stop
    $null = $service.Connect()
    $tasks = $service.GetRunningTasks(1)
    $seen = 0
    foreach ($task in $tasks) {
        $seen++
        if ($seen -gt 256) { throw 'Task visibility limit' }
        @{ Path=[string] $task.Path; Engine=[int] $task.EnginePID; Key=[guid] $task.InstanceGuid }
    }
    if ($seen -ne $tasks.Count) { throw 'Incomplete task list' }
}

function Get-DesktopCacheState($Account, [int] $SessionId, [datetime] $Since, $Baseline) {
    if ($null -eq $Baseline) { return 'unknown' }
    try {
        $tasks = @(Get-DesktopTaskSnapshot)
        $found = @()
        foreach ($task in $tasks) {
            if ($task.Path -ne '\Microsoft\Windows\Wininet\CacheTask') { continue }
            if ($task.Key -eq [guid]::Empty -or $task.Engine -le 0) { return 'unknown' }
            if (@($Baseline | Where-Object { $_.Key -eq $task.Key -or $_.Engine -eq $task.Engine }).Count) {
                continue
            }
            $workers = @(Get-CimInstance Win32_Process -Filter "ProcessId=$($task.Engine)" -OperationTimeoutSec 3 -ErrorAction Stop)
            if ($workers.Count -ne 1 -or $workers[0].ProcessId -ne $task.Engine) { return 'unknown' }
            $worker = $workers[0]
            if ($worker.SessionId -ne $SessionId -or $worker.CreationDate.ToUniversalTime() -lt $Since) { continue }
            $owner = Invoke-CimMethod -InputObject $worker -MethodName GetOwnerSid -OperationTimeoutSec 3 -ErrorAction Stop
            if ($owner.ReturnValue -ne 0 -or -not $owner.Sid) { return 'unknown' }
            if ($owner.Sid -ne $Account.SID.Value) { continue }
            if ($worker.ExecutablePath -ne 'C:\Windows\System32\taskhostw.exe') { return 'unexpected' }
            $found += $task.Engine
            if ($found.Count -gt 1) { return 'ambiguous' }
        }
        if (-not $found.Count) { return 'absent' }
        if (@($tasks | Where-Object { $_.Engine -eq $found[0] }).Count -ne 1) { return 'shared' }
        return 'dedicated'
    } catch { return 'unknown' }
}

function Wait-DesktopCache($Account, [int] $SessionId, [datetime] $Since, $Baseline) {
    foreach ($pause in 0,5,15,40,60) {
        if ($pause) { Start-Sleep -Seconds $pause }
        $state = Get-DesktopCacheState $Account $SessionId $Since $Baseline
        Write-Host "Disposable cache after_exit=$state"
        if ($state -notin 'dedicated','shared') { return }
    }
}
