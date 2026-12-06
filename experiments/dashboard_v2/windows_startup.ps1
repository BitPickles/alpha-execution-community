# Fixed Windows Task Scheduler COM bridge. Configuration arrives as JSON data on stdin.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
try {
    $profileData = [Console]::In.ReadToEnd() | ConvertFrom-Json
    if ($profileData.workspace -cnotmatch '^[0-9a-f]{24}$' -or
        $profileData.operation -cnotin @('read', 'enable', 'disable', 'validate', 'retarget')) { throw 'invalid data' }
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $sid = $identity.User.Value
    $title = 'AlphaExecutionCommunity Dashboard ' + $sid + ' ' + $profileData.workspace
    $source = 'AlphaExecutionCommunity.Dashboard.Startup.v1/' + $sid + '/' + $profileData.workspace
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $folder = $service.GetFolder('\')

    function Find-Task {
        try { return $folder.GetTask($title) }
        catch {
            if ($_.Exception.HResult -eq -2147024894) { return $null } # ERROR_FILE_NOT_FOUND
            throw
        }
    }
    function Current-User($value) {
        if ($value -eq $sid -or $value -eq $identity.Name) { return $true }
        if (!$value) { return $false }
        # The COM getter may return an unqualified account name even when
        # the registered XML contains the SID. Compare the actual identity.
        try { return ([Security.Principal.NTAccount]$value).Translate([Security.Principal.SecurityIdentifier]).Value -eq $sid }
        catch { return $false }
    }
    function Inspect-Task($task, $expected=$profileData, $definition=$task.Definition) {
        if ($null -eq $task) { return @{state='ABSENT'; enabled=$false} }
        $principal = $definition.Principal
        if ($definition.RegistrationInfo.Source -cne $source -or !(Current-User $principal.UserId) -or
            $principal.LogonType -ne 3 -or $principal.RunLevel -ne 0 -or $definition.Actions.Count -ne 1 -or
            $definition.Triggers.Count -ne 1) { return @{state='CONFLICT'; enabled=$null} }
        $run = $definition.Actions.Item(1)
        $trigger = $definition.Triggers.Item(1)
        if ($run.Type -ne 0 -or [IO.Path]::GetFileName($run.Path) -ine 'pythonw.exe' -or
            $run.Arguments -cnotmatch '^(?:-X utf8 -m experiments\.dashboard_v2\.server|-I -B -m experiments\.dashboard_v2\.m4_runtime) --dashboard-access local --port [0-9]+ --operations-dir ' -or
            $trigger.Type -ne 9 -or !(Current-User $trigger.UserId)) { return @{state='CONFLICT'; enabled=$null} }
        $settings = $definition.Settings
        $matchesProfile = $run.Path -ieq $expected.program -and $run.WorkingDirectory -ieq $expected.cwd -and
            $run.Arguments -ceq $expected.arguments -and $settings.RestartCount -eq $expected.retries -and
            [Xml.XmlConvert]::ToTimeSpan($settings.RestartInterval).TotalMinutes -eq $expected.retryMinutes -and
            [Xml.XmlConvert]::ToTimeSpan($settings.ExecutionTimeLimit).TotalSeconds -eq 0 -and
            $settings.MultipleInstances -eq 2 -and $trigger.Enabled -and $trigger.Repetition.Interval -and
            [Xml.XmlConvert]::ToTimeSpan($trigger.Repetition.Interval).TotalMinutes -eq $expected.retryMinutes -and
            !$trigger.Repetition.Duration -and !$trigger.Repetition.StopAtDurationEnd -and
            !$settings.DisallowStartIfOnBatteries -and !$settings.StopIfGoingOnBatteries
        $enabled = [bool]$task.Enabled
        $state = if (!$matchesProfile) { 'CHANGED' } elseif ($enabled) { 'ENABLED' } else { 'DISABLED' }
        $last = $task.LastRunTime
        $ran = $last -and $last.Year -gt 2000
        return @{state=$state; enabled=$enabled; schedulerState=@('UNKNOWN','DISABLED','QUEUED','READY','RUNNING')[[int]$task.State];
                 lastRunAt=if ($ran) { $last.ToUniversalTime().ToString('o') } else { $null };
                 lastExitCode=if ($ran) { [int64]$task.LastTaskResult } else { $null }}
    }
    function New-Definition {
        $definition = $service.NewTask(0)
        $definition.RegistrationInfo.Source = $source
        $definition.RegistrationInfo.Author = 'Alpha Execution Dashboard'
        $definition.RegistrationInfo.Description = 'Start this local Dashboard when its owner signs in.'
        $definition.Principal.UserId = $sid
        $definition.Principal.LogonType = 3 # TASK_LOGON_INTERACTIVE_TOKEN
        $definition.Principal.RunLevel = 0  # TASK_RUNLEVEL_LUA
        $trigger = $definition.Triggers.Create(9) # TASK_TRIGGER_LOGON
        $trigger.UserId = $sid
        # Recover after an application exits as well as when a launch fails.
        # IgnoreNew keeps the existing healthy scheduled instance running.
        $trigger.Repetition.Interval = 'PT' + $profileData.retryMinutes + 'M'
        $trigger.Repetition.StopAtDurationEnd = $false
        $run = $definition.Actions.Create(0)
        $run.Path = $profileData.program
        $run.Arguments = $profileData.arguments
        $run.WorkingDirectory = $profileData.cwd
        $settings = $definition.Settings
        $settings.RestartInterval = 'PT' + $profileData.retryMinutes + 'M'
        $settings.RestartCount = $profileData.retries
        $settings.ExecutionTimeLimit = 'PT0S'
        $settings.MultipleInstances = 2 # TASK_INSTANCES_IGNORE_NEW
        $settings.DisallowStartIfOnBatteries = $false
        $settings.StopIfGoingOnBatteries = $false
        $settings.StartWhenAvailable = $true
        $settings.Enabled = $true
        return $definition
    }
    function Other-WorkspaceUsesPort {
        $namePrefix = 'AlphaExecutionCommunity Dashboard ' + $sid + ' '
        $sourcePrefix = 'AlphaExecutionCommunity.Dashboard.Startup.v1/' + $sid + '/'
        foreach ($other in $folder.GetTasks(0)) {
            if ($other.Name -eq $title -or !$other.Name.StartsWith($namePrefix) -or !$other.Enabled) { continue }
            $otherDef = $other.Definition
            if (!$otherDef.RegistrationInfo.Source -or !$otherDef.RegistrationInfo.Source.StartsWith($sourcePrefix) -or
                !(Current-User $otherDef.Principal.UserId) -or $otherDef.Actions.Count -ne 1) { continue }
            $exec = $otherDef.Actions.Item(1)
            if ($exec.Type -eq 0 -and [IO.Path]::GetFileName($exec.Path) -ieq 'pythonw.exe' -and
                $exec.Arguments -cmatch ('^(?:-X utf8 -m experiments\.dashboard_v2\.server|-I -B -m experiments\.dashboard_v2\.m4_runtime) --dashboard-access local --port ' + [int]$profileData.port + ' --operations-dir ')) {
                return $true
            }
        }
        return $false
    }
    $task = Find-Task
    $definition = $task.Definition
    $result = Inspect-Task $task $profileData $definition
    if ($profileData.operation -eq 'retarget') {
        $old = $profileData.previous
        if ($old.workspace -cne $profileData.workspace -or $old.port -ne $profileData.port) { throw 'workspace changed' }
        if ($result.state -eq 'CHANGED') {
            # Retarget exactly the definition that matched the previous profile.
            $before = Inspect-Task $task $old $definition
            if ($before.state -notin @('ENABLED','DISABLED')) { throw 'previous task changed' }
            $action = $definition.Actions.Item(1)
            $action.Path = $profileData.program
            $action.WorkingDirectory = $profileData.cwd
            $action.Arguments = $profileData.arguments
            $definition.Settings.Enabled = $before.enabled
            # TASK_UPDATE | TASK_IGNORE_REGISTRATION_TRIGGERS; keep the existing task, trigger and settings.
            $null = $folder.RegisterTaskDefinition($title, $definition, 36, $sid, $null, 3, $null)
            $result = Inspect-Task (Find-Task)
            if ($result.state -ne $before.state) { throw 'task update incomplete' }
        }
    } elseif ($profileData.operation -eq 'enable' -and $result.state -in @('ABSENT','CHANGED','DISABLED') -and (Other-WorkspaceUsesPort)) {
        $result = @{state='PORT_RESERVED'; enabled=$false}
    } elseif ($result.state -ne 'CONFLICT') {
        if ($profileData.operation -eq 'validate') {
            # TASK_VALIDATE_ONLY validates the native definition without registering or running it.
            $definition = New-Definition
            $fresh = Inspect-Task ([pscustomobject]@{Definition=$definition; Enabled=$true; State=3; LastRunTime=$null})
            if ($fresh.state -ne 'ENABLED') { throw 'Definition failed the ownership and settings checks' }
            $null = $folder.RegisterTaskDefinition($title, $definition, 1, $sid, $null, 3, $null)
            $result = @{state='VALIDATED'}
        } elseif ($profileData.operation -eq 'enable' -and $result.state -ne 'ENABLED') {
            $flag = if ($result.state -eq 'ABSENT') { 2 } else { 4 } # TASK_CREATE or TASK_UPDATE
            $null = $folder.RegisterTaskDefinition($title, (New-Definition), $flag, $sid, $null, 3, $null)
            $result = Inspect-Task (Find-Task)
        } elseif ($profileData.operation -eq 'disable' -and $result.state -ne 'ABSENT') {
            $folder.DeleteTask($title, 0)
            $result = Inspect-Task (Find-Task)
        }
    }
} catch {
    $result = @{error=if ($_.Exception.HResult -eq -2147024891) { 'DENIED' } else { 'UNAVAILABLE' }}
}
[Console]::WriteLine(($result | ConvertTo-Json -Depth 3 -Compress))
