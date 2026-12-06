$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$who = [Security.Principal.WindowsIdentity]::GetCurrent()
$sid = $who.User.Value
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$found = @()
foreach ($task in $scheduler.GetFolder('\').GetTasks(1)) {
    if ($task.Name -cnotmatch ('^AlphaExecutionCommunity Dashboard ' + [regex]::Escape($sid) + ' ([a-f0-9]{24})$')) { continue }
    $workspace = $Matches[1]
    $def = $task.Definition
    if ($def.RegistrationInfo.Source -cne ('AlphaExecutionCommunity.Dashboard.Startup.v1/'+$sid+'/'+$workspace) -or
        $def.RegistrationInfo.Author -cne 'Alpha Execution Dashboard' -or $def.Principal.RunLevel -ne 0 -or
        $def.Principal.LogonType -ne 3 -or $def.Actions.Count -ne 1 -or $def.Actions.Item(1).Type -ne 0) { continue }
    $user = $def.Principal.UserId
    if ($user -ne $sid -and $user -ne $who.Name) {
        try { if (([Security.Principal.NTAccount]$user).Translate([Security.Principal.SecurityIdentifier]).Value -ne $sid) { continue } }
        catch { continue }
    }
    $action = $def.Actions.Item(1)
    if ([IO.Path]::GetFileName($action.Path) -ine 'pythonw.exe') { continue }
    $found += @{workspace=$workspace;arguments=$action.Arguments}
}
ConvertTo-Json -InputObject @($found) -Compress
