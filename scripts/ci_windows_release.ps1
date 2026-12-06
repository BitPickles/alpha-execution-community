# Run the release checks with the same Windows token type as a desktop user.
[CmdletBinding()]
param([string]$WorkerRoot, [string]$PythonExe, [string]$GitExe)

$ErrorActionPreference = 'Stop'
if ($WorkerRoot) {
    Start-Transcript -Path (Join-Path $WorkerRoot 'build.log') | Out-Null
    try {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = [Security.Principal.WindowsPrincipal]::new($identity)
        if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
            throw 'The build worker must use an ordinary Windows account.'
        }
        $env:TEMP = New-Item -ItemType Directory -Path (Join-Path $WorkerRoot 'temp')
        $env:TMP = $env:TEMP
        $env:PYTHONUTF8 = '1'
        $env:Path = "$(Split-Path $GitExe);$(Split-Path $PythonExe);$env:Path"
        $checkout = New-Item -ItemType Directory -Path (Join-Path $WorkerRoot 'src')
        Set-Location -LiteralPath $checkout.FullName
        & $GitExe init --quiet
        if ($LASTEXITCODE) { throw 'Could not initialize checkout.' }
        & $GitExe config core.autocrlf false
        if ($LASTEXITCODE) { throw 'Could not configure checkout.' }
        & $GitExe fetch --quiet --no-tags (Join-Path $WorkerRoot 'source.bundle') HEAD
        if ($LASTEXITCODE) { throw 'Could not load the release commit.' }
        & $GitExe checkout --quiet --detach FETCH_HEAD
        if ($LASTEXITCODE) { throw 'Could not check out the release commit.' }
        & $PythonExe -X utf8 -m scripts.build_community --output (Join-Path $WorkerRoot 'dist')
        if ($LASTEXITCODE) { throw "Build failed with exit code $LASTEXITCODE." }
        exit 0
    } catch {
        Write-Output $_.Exception.Message
        exit 1
    } finally {
        Stop-Transcript | Out-Null
    }
}

if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'This wrapper provisions an account on an ephemeral GitHub-hosted runner.'
}
$root = New-Item -ItemType Directory -Path (Join-Path $env:SystemDrive 'aebuild')
$userName = 'ReleaseWorker'
$taskName = 'CommunityWindowsBuild'
$random = [Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(32)) + 'aA1!'
$worker = New-LocalUser -Name $userName -Password (ConvertTo-SecureString $random -AsPlainText -Force)
$usersGroup = Get-LocalGroup -SID 'S-1-5-32-545'
if (!(Get-LocalGroupMember -Group $usersGroup | Where-Object SID -eq $worker.SID)) {
    Add-LocalGroupMember -Group $usersGroup -Member $worker
}
& icacls.exe $root.FullName /grant ("*{0}:(OI)(CI)M" -f $worker.SID.Value)
if ($LASTEXITCODE) { throw 'Could not grant the worker its build directory.' }
$python = (Get-Command python.exe).Source
$git = (Get-Command git.exe).Source
& $git bundle create (Join-Path $root 'source.bundle') HEAD
if ($LASTEXITCODE) { throw 'Could not export the release commit.' }
Copy-Item -LiteralPath $PSCommandPath -Destination (Join-Path $root 'worker.ps1')
$arguments = '-NoProfile -NonInteractive -ExecutionPolicy RemoteSigned -File "{0}\worker.ps1" -WorkerRoot "{0}" -PythonExe "{1}" -GitExe "{2}"' -f $root,$python,$git
$action = New-ScheduledTaskAction -Execute (Get-Command pwsh.exe).Source -Argument $arguments -WorkingDirectory $root
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 65)
Register-ScheduledTask -TaskName $taskName -Action $action -Settings $settings -User "$env:COMPUTERNAME\$userName" -Password $random -RunLevel Limited | Out-Null
Start-ScheduledTask -TaskName $taskName
$log = Join-Path $root 'build.log'
$lines = 0
do {
    Start-Sleep -Seconds 5
    if (Test-Path -LiteralPath $log) {
        $content = @(Get-Content -LiteralPath $log)
        $content | Select-Object -Skip $lines | Write-Output
        $lines = $content.Count
    }
    $state = (Get-ScheduledTask -TaskName $taskName).State
} while ($state -in 'Running','Queued')
$result = (Get-ScheduledTaskInfo -TaskName $taskName).LastTaskResult
if ($result -ne 0) { throw "Ordinary-user release build returned $result." }
Copy-Item -LiteralPath (Join-Path $root 'dist') -Destination (Join-Path $env:GITHUB_WORKSPACE 'dist') -Recurse
