<#
.SYNOPSIS
Registers the Personal Health sign-in tasks for the current user (limited run level).

.DESCRIPTION
-Storage sqlite (default) registers the two application tasks as before:
  Personal Health Dashboard   python -m scripts.run_local_sync dashboard
  Personal Health Receiver    python -m scripts.run_local_sync serve
and removes the two storage tasks below if this script registered them (rollback,
docs/architecture/LOCAL_STORAGE.md section 8). It does not stop the containers.

-Storage postgres (ADR-015) registers four tasks:
  Personal Health Storage     at sign-in: python -m scripts.local_storage start
                              (waits up to 10 minutes for Docker, compose up --wait, checks
                              bindings and image digests, compose down without -v on a mismatch)
  Personal Health Dashboard   at sign-in: ... dashboard --storage postgres
  Personal Health Receiver    at sign-in: ... serve --storage postgres
  Personal Health Backup      daily at -BackupTime, or as soon as possible after a missed run:
                              python -m scripts.local_storage backup --kind scheduled

Start-up order: the four tasks start independently. The dashboard answers 503 "starting"
and the receiver spools uploads until PostgreSQL is ready; the Storage task waits for the
Docker engine; the Backup task fails with exit 1 if the database is not running, and Task
Scheduler retries it twice, 15 minutes apart.

When the storage tasks exist, re-registering needs an explicit -Storage, so running the
script without it never rolls back by accident. -Uninstall removes all four. -WhatIf shows
every change without making it.
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [switch]$Uninstall,
    [ValidateSet('sqlite', 'postgres')]
    [string]$Storage = 'sqlite',
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')]
    [string]$BackupTime = '13:00'
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$checkout = Split-Path -Parent $PSScriptRoot
$python = Join-Path $checkout '.venv\Scripts\python.exe'
$taskPath = '\'
$identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$userSid = $identity.User.Value
$profileHome = Join-Path $env:LOCALAPPDATA 'PersonalHealthSync'

# Name -> description this script gives the task. A task with another description, or owned by
# another user, is not ours and is never changed.
$appTasks = [ordered]@{
    'Personal Health Dashboard' = @{ Runner = 'dashboard'; Description = 'Personal Health local sync (dashboard)' }
    'Personal Health Receiver' = @{ Runner = 'serve'; Description = 'Personal Health local sync (serve)' }
}
$storageTasks = [ordered]@{
    'Personal Health Storage' = @{ Arguments = '-m scripts.local_storage start'; Description = 'Personal Health local storage (start)' }
    'Personal Health Backup' = @{ Arguments = '-m scripts.local_storage backup --kind scheduled'; Description = 'Personal Health local storage (backup)' }
}
$allNames = @($appTasks.Keys) + @($storageTasks.Keys)

function Get-OwnedDescription([string]$name) {
    if ($appTasks.Contains($name)) { return $appTasks[$name].Description }
    return $storageTasks[$name].Description
}

$existing = @{}
Get-ScheduledTask -TaskPath $taskPath | Where-Object { $allNames -contains $_.TaskName } |
    ForEach-Object { $existing[$_.TaskName] = $_ }

foreach ($name in $allNames) {
    $task = $existing[$name]
    if (-not $task) {
        continue
    }
    $taskUser = $task.Principal.UserId
    if ($taskUser -and $taskUser -notlike 'S-1-*') {
        try {
            $account = [System.Security.Principal.NTAccount]::new($taskUser)
            $taskUser = $account.Translate([System.Security.Principal.SecurityIdentifier]).Value
        }
        catch [System.Security.Principal.IdentityNotMappedException] {
            $taskUser = $null
        }
    }
    if ($task.Description -ne (Get-OwnedDescription $name) -or $taskUser -ne $userSid) {
        throw "A task named '$name' already exists and is outside this registration."
    }
}

if ($Uninstall) {
    foreach ($name in $allNames) {
        if ($existing[$name] -and $PSCmdlet.ShouldProcess($name, 'Unregister scheduled task')) {
            Unregister-ScheduledTask -TaskName $name -TaskPath $taskPath -Confirm:$false
        }
    }
    return
}

$storageRegistered = @($storageTasks.Keys | Where-Object { $existing[$_] }).Count -gt 0
if ($storageRegistered -and -not $PSBoundParameters.ContainsKey('Storage')) {
    throw 'The PostgreSQL storage tasks are registered. Pass -Storage postgres to keep them, or -Storage sqlite to roll back to the SQLite stores.'
}

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'The checkout virtual environment is missing. Run uv sync --locked before registering the tasks.'
}
if (-not (Test-Path -LiteralPath (Join-Path $profileHome 'profile.json') -PathType Leaf)) {
    throw 'The default Personal Health sync profile is missing. Set it up before registering the tasks.'
}
if ($Storage -eq 'postgres') {
    if (-not (Test-Path -LiteralPath (Join-Path $profileHome 'storage\storage.json') -PathType Leaf)) {
        throw 'Local storage is not initialised. Run uv run --locked python -m scripts.local_storage init first.'
    }
    # The applications must understand --storage (STORAGE-10) before they are told to use it.
    Push-Location -LiteralPath $checkout
    try {
        $help = & $python -m scripts.run_local_sync dashboard --help 2>&1 | Out-String
    }
    finally {
        Pop-Location
    }
    if ($help -notmatch '--storage') {
        throw "This checkout's scripts/run_local_sync.py has no --storage option yet; -Storage postgres needs STORAGE-10."
    }
}

$principal = New-ScheduledTaskPrincipal -UserId $userSid -LogonType Interactive -RunLevel Limited
$logon = New-ScheduledTaskTrigger -AtLogOn -User $userSid
$appSettingsOptions = @{
    AllowStartIfOnBatteries = $true
    DontStopIfGoingOnBatteries = $true
    StartWhenAvailable = $true
    ExecutionTimeLimit = [TimeSpan]::Zero
    MultipleInstances = 'IgnoreNew'
    RestartCount = 3
    RestartInterval = New-TimeSpan -Minutes 1
}
$appSettings = New-ScheduledTaskSettingsSet @appSettingsOptions

function Register-OwnedTask([string]$name, $definition) {
    if ($PSCmdlet.ShouldProcess($name, 'Register scheduled task')) {
        Register-ScheduledTask -TaskName $name -TaskPath $taskPath -InputObject $definition -Force | Out-Null
        Write-Output "Registered '$name'."
    }
}

if ($Storage -eq 'postgres') {
    $startSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 30) -MultipleInstances IgnoreNew
    $spec = $storageTasks['Personal Health Storage']
    $action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $checkout -Argument $spec.Arguments
    Register-OwnedTask 'Personal Health Storage' (New-ScheduledTask -Action $action -Principal $principal -Trigger $logon -Settings $startSettings -Description $spec.Description)
}

foreach ($name in $appTasks.Keys) {
    $runner = $appTasks[$name].Runner
    $arguments = "-m scripts.run_local_sync $runner"
    if ($Storage -eq 'postgres') {
        $arguments += ' --storage postgres'
    }
    $action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $checkout -Argument $arguments
    Register-OwnedTask $name (New-ScheduledTask -Action $action -Principal $principal -Trigger $logon -Settings $appSettings -Description $appTasks[$name].Description)
}

if ($Storage -eq 'postgres') {
    $daily = New-ScheduledTaskTrigger -Daily -At $BackupTime
    $backupSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 3) -MultipleInstances IgnoreNew `
        -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
    $spec = $storageTasks['Personal Health Backup']
    $action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $checkout -Argument $spec.Arguments
    Register-OwnedTask 'Personal Health Backup' (New-ScheduledTask -Action $action -Principal $principal -Trigger $daily -Settings $backupSettings -Description $spec.Description)
}
else {
    foreach ($name in $storageTasks.Keys) {
        if ($existing[$name] -and $PSCmdlet.ShouldProcess($name, 'Unregister scheduled task (rollback to SQLite)')) {
            Unregister-ScheduledTask -TaskName $name -TaskPath $taskPath -Confirm:$false
            Write-Output "Unregistered '$name'. The containers keep running until you stop them."
        }
    }
}
