<#
.SYNOPSIS
Retired. The Personal Health system runs in containers; this is kept only for rollback.

.DESCRIPTION
Since the container cutover (13 December 2026) the system runs on the container platform
and is controlled from http://127.0.0.1:3110/system, or with the docker compose commands in
docs/USER_GUIDE.md ("Run everything in containers"). Without -Legacy this script only says so and
changes nothing (CONT-20, decision C5 of docs/architecture/CONTAINER_PLATFORM.md).

-Legacy keeps what the rollback in docs/runbooks/CONTAINER_CUTOVER.md needs, until the owner
closes the rollback window:

  status   shows the two Windows sign-in tasks (task state, last run and result, listening
           port and process), the containers of the storage project and the mobile backend.
           It changes nothing and sends no request to the services.
  start    starts the Personal Health Receiver task, then the Personal Health Dashboard task,
           and waits for their ports.
  stop     stops the dashboard task, then the receiver task, and any python process the task
           launcher left behind for that app.
  restart  stop, then start.

start, stop and restart act on the dashboard and the receiver only. They never start or stop
storage or the mobile backend: the Compose project personal-health-local is the container
platform now, and the old storage commands would recreate PostgreSQL and Qdrant with the old
settings. Use -Only dashboard or -Only receiver to act on one of the two. -WhatIf shows what
would happen without doing it. The Backup and Storage tasks are never started or stopped here.

.EXAMPLE
.\health -Legacy status
.\health -Legacy start -Only dashboard,receiver
.\health -Legacy stop -Only dashboard -WhatIf
#>
[CmdletBinding(SupportsShouldProcess)]
param(
    [Parameter(Position = 0)]
    [ValidateSet('status', 'start', 'stop', 'restart')]
    [string]$Action = 'status',
    [switch]$Legacy,
    [string[]]$Only,
    [int]$DashboardPort = 3110,
    [int]$ReceiverPort = 8743,
    [int]$WaitSeconds = 30
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

if (-not $Legacy) {
    Write-Host 'The Personal Health system now runs in containers.' -ForegroundColor Cyan
    Write-Host 'Control it from http://127.0.0.1:3110/system, or with the docker compose commands in'
    Write-Host 'docs\USER_GUIDE.md under "Run everything in containers". The health command no longer starts or'
    Write-Host 'stops anything.'
    Write-Host ''
    Write-Host 'Rollback to the Windows sign-in tasks only (docs\runbooks\CONTAINER_CUTOVER.md):'
    Write-Host '  .\health -Legacy status'
    Write-Host '  .\health -Legacy start -Only dashboard,receiver'
    # An action given without -Legacy did nothing; say so in the exit code.
    if ($PSBoundParameters.ContainsKey('Action') -or $PSBoundParameters.ContainsKey('Only')) { exit 2 }
    exit 0
}

# Load these up front so -WhatIf does not report their alias set-up as actions.
$askedWhatIf = $WhatIfPreference
$WhatIfPreference = $false
Import-Module ScheduledTasks, NetTCPIP, CimCmdlets -Verbose:$false
$WhatIfPreference = $askedWhatIf

$changing = $Action -ne 'status'
$allowed = if ($changing) { @('dashboard', 'receiver') } else { @('storage', 'dashboard', 'receiver', 'mobile') }
if (-not $PSBoundParameters.ContainsKey('Only')) { $Only = $allowed }
# health.cmd passes "-Only dashboard,receiver" as one string; accept both forms.
$Only = @($Only | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim().ToLowerInvariant() } | Where-Object { $_ })
foreach ($part in $Only) {
    if ($changing -and $part -in @('storage', 'mobile')) {
        Write-Host "Refused: '$Action' no longer acts on $part. It runs on the container platform; use" -ForegroundColor Red
        Write-Host 'http://127.0.0.1:3110/system or the docker compose commands in docs\USER_GUIDE.md. Nothing was changed.' -ForegroundColor Red
        exit 1
    }
    if ($part -notin $allowed) {
        throw "Unknown part '$part'. Use $($allowed -join ', ')."
    }
}

$checkout = Split-Path -Parent $PSScriptRoot
$storageProject = 'personal-health-local'
$storageEnv = Join-Path $env:LOCALAPPDATA 'PersonalHealthSync\storage\compose.env'

$apps = [ordered]@{
    receiver  = @{ Task = 'Personal Health Receiver'; Runner = 'serve'; Port = $ReceiverPort; Label = 'Receiver' }
    dashboard = @{ Task = 'Personal Health Dashboard'; Runner = 'dashboard'; Port = $DashboardPort; Label = 'Dashboard' }
}

function Write-Line([string]$label, [string]$state, [string]$detail = '') {
    $script:states += [pscustomobject]@{ Part = $label; State = $state }
    $colour = switch -Regex ($state) {
        '^(running|healthy|listening)' { 'Green' }
        '^platform' { 'Cyan' }
        '^(stopped|not set up|not registered|exited|ready)' { 'Yellow' }
        default { 'Red' }
    }
    Write-Host ('{0,-11}' -f $label) -NoNewline
    Write-Host ('{0,-16}' -f $state) -ForegroundColor $colour -NoNewline
    Write-Host $detail
}

function Get-Task([string]$name) {
    Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
}

function Get-Listener([int]$port) {
    Get-NetTCPConnection -State Listen -LocalPort $port -ErrorAction SilentlyContinue | Select-Object -First 1
}

# Python processes that run this runner (the venv launcher and the interpreter it starts).
function Get-AppProcess([string]$runner) {
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match "scripts\.run_local_sync\s+$runner(\s|$)" }
}

function Test-PostgresStorage {
    if (Get-Task 'Personal Health Storage') { return $true }
    # Initialised by scripts.local_storage init; research uses it even when the apps use SQLite.
    if (Test-Path -LiteralPath $storageEnv -PathType Leaf) { return $true }
    $task = Get-Task 'Personal Health Dashboard'
    return [bool]($task -and ($task.Actions | Where-Object { $_.Arguments -match '--storage postgres' }))
}

function Test-Docker {
    $null = & docker info --format '{{.ServerVersion}}' 2>$null
    return $LASTEXITCODE -eq 0
}

# Docker templates take a label name with dots only as a quoted string. Windows PowerShell 5.1
# drops embedded double quotes when it calls docker, which then fails with
# 'function "com" not defined'; a Go raw string in backticks passes through unchanged.
function Get-MobileContainer {
    $lines = & docker ps -a --filter 'label=com.docker.compose.service=mobile-api' --format '{{.ID}}|{{.Names}}|{{.State}}|{{.Status}}|{{.Label `com.docker.compose.project`}}' 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $lines) { return @() }
    foreach ($line in @($lines)) {
        $id, $name, $state, $status, $project = $line -split '\|', 5
        [pscustomobject]@{ Id = $id; Name = $name; State = $state; Status = $status; Project = $project }
    }
}

function Get-StorageContainer {
    $lines = & docker ps -a --filter "label=com.docker.compose.project=$storageProject" --format '{{.Label `com.docker.compose.service`}}|{{.State}}|{{.Status}}' 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $lines) { return @() }
    foreach ($line in @($lines)) {
        $service, $state, $status = $line -split '\|', 3
        [pscustomobject]@{ Service = $service; State = $state; Status = $status }
    }
}

function Wait-Port([int]$port, [bool]$listening) {
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if ([bool](Get-Listener $port) -eq $listening) { return $true }
        Start-Sleep -Milliseconds 500
    }
    return $false
}

# ------------------------------------------------------------------ status

function Show-Status {
    Write-Host '== Status of the legacy Personal Health tasks (rollback only) ==' -ForegroundColor Cyan
    Write-Host "Checkout: $checkout"
    Write-Host ''
    $script:states = @()
    $docker = Test-Docker

    if ($Only -contains 'storage') {
        $containers = if ($docker) { @(Get-StorageContainer) } else { @() }
        $platform = @($containers | Where-Object { $_.Service -notin @('postgres', 'qdrant') })
        if (-not $docker) {
            Write-Line 'Storage' 'docker off' 'Docker Desktop is not running'
        }
        elseif ($platform) {
            # The container platform owns the project: summarise it instead of listing every service.
            $running = @($containers | Where-Object { $_.State -eq 'running' }).Count
            Write-Line 'Storage' 'platform' ("$storageProject is the container platform: $running of $($containers.Count) containers running. See http://127.0.0.1:3110/system")
        }
        elseif (-not (Test-PostgresStorage)) {
            Write-Line 'Storage' 'not set up' 'no PostgreSQL storage (the apps use SQLite)'
        }
        elseif (-not $containers) {
            Write-Line 'Storage' 'stopped' 'no containers'
        }
        else {
            foreach ($item in $containers) {
                $state = if ($item.Status -match 'healthy\)') { 'healthy' } else { $item.State }
                Write-Line 'Storage' $state "$($item.Service): $($item.Status)"
            }
        }
    }

    foreach ($key in $apps.Keys) {
        if ($Only -notcontains $key) { continue }
        $app = $apps[$key]
        $task = Get-Task $app.Task
        $listener = Get-Listener $app.Port
        $taskText = 'task not registered'
        if ($task) {
            $info = $task | Get-ScheduledTaskInfo
            $result = '0x{0:X}' -f $info.LastTaskResult
            $taskText = "task $($task.State), last run $($info.LastRunTime), result $result"
        }
        if ($listener -and @(Get-AppProcess $app.Runner)) {
            Write-Line $app.Label 'running' "port $($app.Port), process $($listener.OwningProcess); $taskText"
        }
        elseif ($listener) {
            # After the cutover the containers hold these ports; that is not this task running.
            Write-Line $app.Label 'port in use' "port $($app.Port) is held by process $($listener.OwningProcess), not by this task (probably the containers); $taskText"
        }
        elseif ($task -and $task.State -eq 'Running') {
            Write-Line $app.Label 'starting' "task running but port $($app.Port) is not open yet; $taskText"
        }
        elseif ($task) {
            Write-Line $app.Label 'stopped' $taskText
        }
        else {
            Write-Line $app.Label 'not registered' 'run scripts\register_local_health.ps1'
        }
    }

    if ($Only -contains 'mobile') {
        $mobile = if ($docker) { @(Get-MobileContainer) } else { @() }
        if (-not $docker) { Write-Line 'Mobile' 'docker off' '' }
        elseif (-not $mobile) { Write-Line 'Mobile' 'not set up' 'optional; see docs\architecture\NATIVE_HEALTH.md' }
        foreach ($item in $mobile) {
            Write-Line 'Mobile' $item.State "$($item.Name) (project $($item.Project)): $($item.Status)"
        }
    }

    if ($Only -contains 'storage' -or $Only -contains 'mobile') {
        Write-Host ''
        Write-Host 'Storage and the mobile backend are shown only; this command never starts or stops them.'
    }

    # Parts that are not set up are optional and do not count as down.
    $down = @($script:states | Where-Object { $_.State -notmatch '^(running|healthy|not set up|platform)' })
    Write-Host ''
    if (-not $down) {
        Write-Host 'Overall: everything shown that is set up is running.' -ForegroundColor Green
    }
    else {
        $names = @(foreach ($item in $down) { "$($item.Part) ($($item.State))" }) -join ', '
        Write-Host "Overall: not running: $names" -ForegroundColor Yellow
    }
}

# ------------------------------------------------------------------ start / stop

$script:step = 0
$script:steps = 0
$script:problems = 0

function Write-Step([string]$text) {
    $script:step += 1
    Write-Host ('[{0}/{1}] {2}... ' -f $script:step, $script:steps, $text) -NoNewline
}

function Write-Result([string]$text, [string]$kind = 'ok') {
    $colour = switch ($kind) { 'ok' { 'Green' } 'skip' { 'Yellow' } default { 'Red' } }
    if ($kind -eq 'fail') { $script:problems += 1 }
    Write-Host $text -ForegroundColor $colour
}

function Start-App([string]$key) {
    $app = $apps[$key]
    Write-Step "Starting $($app.Label) (task '$($app.Task)', port $($app.Port))"
    if (Get-Listener $app.Port) {
        if (@(Get-AppProcess $app.Runner)) { Write-Result 'already running' 'skip'; return }
        # After the cutover this is normally the container platform, which must be stopped first.
        Write-Result "port $($app.Port) is in use by another program, probably the containers: stop them first (rollback step 1)" 'fail'
        return
    }
    $task = Get-Task $app.Task
    if (-not $task) { Write-Result 'not registered: run scripts\register_local_health.ps1' 'fail'; return }
    if ($task.State -eq 'Disabled') {
        Write-Result "disabled: re-enable it first (Enable-ScheduledTask -TaskPath '\' -TaskName '$($app.Task)')" 'fail'; return
    }
    if (-not $PSCmdlet.ShouldProcess($app.Task, 'Start scheduled task')) { Write-Result 'dry run' 'skip'; return }
    Start-ScheduledTask -TaskPath '\' -TaskName $app.Task
    if (Wait-Port $app.Port $true) { Write-Result "started, listening on port $($app.Port)" }
    else { Write-Result "task started but port $($app.Port) did not open within $WaitSeconds s" 'fail' }
}

function Stop-App([string]$key) {
    $app = $apps[$key]
    Write-Step "Stopping $($app.Label) (task '$($app.Task)', port $($app.Port))"
    $task = Get-Task $app.Task
    $processes = @(Get-AppProcess $app.Runner)
    if (-not ($task -and $task.State -eq 'Running') -and -not $processes -and -not (Get-Listener $app.Port)) {
        Write-Result 'already stopped' 'skip'; return
    }
    if (-not ($task -and $task.State -eq 'Running') -and -not $processes) {
        # Only the port is in use: after the cutover that is the container platform, not this app.
        Write-Result "port $($app.Port) is in use by another program (the container platform?); left alone" 'skip'; return
    }
    $ids = @(foreach ($process in $processes) { $process.ProcessId }) -join ', '
    if (-not $PSCmdlet.ShouldProcess("$($app.Task) and its processes $ids", 'Stop')) {
        Write-Result 'dry run' 'skip'; return
    }
    if ($task -and $task.State -eq 'Running') { Stop-ScheduledTask -TaskPath '\' -TaskName $app.Task }
    # The task's launcher can leave the interpreter behind; stop only this app's own processes.
    foreach ($process in @(Get-AppProcess $app.Runner)) {
        Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    }
    if (Wait-Port $app.Port $false) { Write-Result 'stopped' }
    else {
        $listener = Get-Listener $app.Port
        Write-Result "port $($app.Port) still in use by process $($listener.OwningProcess), which is not this app; left alone" 'fail'
    }
}

function Invoke-Start {
    Write-Host '== Starting the legacy Personal Health tasks (rollback only) ==' -ForegroundColor Cyan
    if ($Only -contains 'receiver') { Start-App 'receiver' }
    if ($Only -contains 'dashboard') { Start-App 'dashboard' }
    Write-Host ''
}

function Invoke-Stop {
    Write-Host '== Stopping the legacy Personal Health tasks ==' -ForegroundColor Cyan
    if ($Only -contains 'dashboard') { Stop-App 'dashboard' }
    if ($Only -contains 'receiver') { Stop-App 'receiver' }
    Write-Host ''
}

$script:steps = $Only.Count * $(if ($Action -eq 'restart') { 2 } else { 1 })
switch ($Action) {
    'status' { Show-Status }
    'start' { Invoke-Start; Show-Status }
    'stop' { Invoke-Stop; Show-Status }
    'restart' { Invoke-Stop; Invoke-Start; Show-Status }
}
if ($script:problems -gt 0) {
    Write-Host ''
    Write-Host "$($script:problems) step(s) failed. See the lines in red above." -ForegroundColor Red
    exit 1
}
