[CmdletBinding()]
param(
    [ValidateSet('Install', 'Start', 'Backup', 'Restore')]
    [string]$Action = 'Start',
    [ValidateSet('public', 'fixture')]
    [string]$Mode = 'public',
    [ValidateRange(0, 65535)]
    [int]$Port = 8913,
    [string]$Python = 'python',
    [string]$EnvironmentDir,
    [string]$DataRoot = (Join-Path $env:LOCALAPPDATA 'AlphaExecutionCommunity\Dashboard'),
    [string]$MonitorDir,
    [string]$TerminalDir,
    [string]$AccountDir,
    [string]$OperationsDir,
    [string]$M4StatusFile,
    [string]$M4DashboardUrl,
    [ValidateSet('fixture', 'private-readonly')]
    [string]$AccountMode = 'fixture',
    [string]$BackupPath,
    [string]$WheelDirectory
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
if (!$EnvironmentDir) { $EnvironmentDir = Join-Path $repoRoot '.venv-dashboard' }
$EnvironmentDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($EnvironmentDir)
$dashboardPython = Join-Path $EnvironmentDir 'Scripts\python.exe'

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Command failed with exit code ${LASTEXITCODE}. $Program"
    }
}

$modeRoot = Join-Path $DataRoot $Mode
if (!$MonitorDir) { $MonitorDir = Join-Path $modeRoot 'monitoring' }
if (!$TerminalDir) { $TerminalDir = Join-Path $modeRoot 'terminal' }
if (!$AccountDir) {
    $AccountDir = if ($AccountMode -eq 'private-readonly') {
        Join-Path $DataRoot 'accounts'
    } else { Join-Path $modeRoot 'accounts' }
}
$MonitorDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($MonitorDir)
$TerminalDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($TerminalDir)
$AccountDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($AccountDir)
if ($OperationsDir) { $OperationsDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OperationsDir) }
$isStateAction = $Action -in @('Backup', 'Restore')
if ($isStateAction) {
    if (!$BackupPath) { throw 'Specify -BackupPath for a local backup or restore.' }
    $BackupPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($BackupPath)
}
if ($WheelDirectory) {
    $WheelDirectory = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($WheelDirectory)
}

Push-Location -LiteralPath $repoRoot
try {
    if ($Action -eq 'Install') {
        $node = Get-Command node.exe -ErrorAction Stop
        $nodeVersion = & $node.Source --version
        if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^v24\.') { throw 'Node.js 24 is required.' }
        Invoke-Checked $Python @('-c', 'import sys, struct; sys.exit(0 if sys.version_info[:2] == (3, 12) and sys.platform == "win32" and struct.calcsize("P") == 8 else "Windows Python 3.12 x64 is required")')
        Invoke-Checked $Python @('-m', 'venv', $EnvironmentDir)
        if (!$WheelDirectory) {
            $wheelRoot = 'tmp/dashboard-wheels'
            $WheelDirectory = Join-Path $wheelRoot 'built'
            $sourceWheel = Join-Path $wheelRoot 'nautilus_trader-1.231.0-cp312-cp312-win_amd64.whl'
            if (!(Test-Path -LiteralPath $sourceWheel)) {
                Invoke-Checked $dashboardPython @('-m', 'pip', 'download', '--no-deps', '--only-binary=:all:', '--dest', $wheelRoot, 'nautilus_trader==1.231.0')
            }
            Invoke-Checked $dashboardPython @('scripts/build_phase2_engine_wheel.py', '--source', $sourceWheel,
                '--output', $WheelDirectory, '--manifest', (Join-Path $wheelRoot 'build.json'))
        }
        Invoke-Checked $dashboardPython @('-m', 'pip', 'install', '--only-binary=:all:', '--require-hashes',
            '--find-links', $WheelDirectory, '-r', 'integrations/nautilus/phase3/requirements.win.lock.txt')
        Invoke-Checked $dashboardPython @('-m', 'pip', 'check')
        Invoke-Checked 'npm.cmd' @('ci', '--prefix', 'monitoring/feed', '--ignore-scripts', '--no-audit', '--no-fund')
        Invoke-Checked 'npm.cmd' @('ci', '--prefix', 'integrations/operations-mcp', '--ignore-scripts', '--no-audit', '--no-fund')
        Invoke-Checked $dashboardPython @('-m', 'experiments.dashboard_v2.server', '--version')
        return
    }
    if (!(Test-Path -LiteralPath $dashboardPython -PathType Leaf)) { throw 'Run -Action Install first.' }
    if ($isStateAction) {
        $stateArguments = @('-X', 'utf8', '-m', 'scripts.dashboard_state', $Action.ToLowerInvariant(), $BackupPath,
            '--monitor', (Join-Path $MonitorDir $Mode), '--terminal', (Join-Path $TerminalDir 'simulation'),
            '--accounts', (Join-Path $AccountDir $AccountMode))
        if ($OperationsDir) { $stateArguments += @('--operations', $OperationsDir) }
        else { $stateArguments += '--auto-operations' }
        Invoke-Checked $dashboardPython $stateArguments
    } else {
        $dashboardArguments = @('-X', 'utf8', '-m', 'experiments.dashboard_v2.server', '--port', "$Port",
            '--dashboard-access', 'local', '--monitor-mode', $Mode, '--monitor-dir', $MonitorDir,
            '--trade-terminal-mode', 'simulation', '--trade-terminal-dir', $TerminalDir,
            '--account-center-mode', $AccountMode, '--account-center-dir', $AccountDir)
        if ($OperationsDir) { $dashboardArguments += @('--operations-dir', $OperationsDir) }
        if ($M4StatusFile) { $dashboardArguments += @('--operations-m4-status-file', $M4StatusFile) }
        Invoke-Checked $dashboardPython $dashboardArguments
    }
} finally {
    Pop-Location
}
