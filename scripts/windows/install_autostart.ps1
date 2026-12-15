# install_autostart.ps1 - register the dashboards + Stage-0 collector to start at logon
# on THIS Windows computer. Self-locating; idempotent (re-run any time to refresh paths).
#
#   powershell -ExecutionPolicy Bypass -File scripts\windows\install_autostart.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\windows\install_autostart.ps1 -Uninstall
#   powershell -ExecutionPolicy Bypass -File scripts\windows\install_autostart.ps1 -ShowWindows
#
# The tasks run WITHOUT a window: pythonw.exe starts scripts\windows\run_hidden.py, which
# runs the bot and writes what it prints to logs\task_<TaskName>.log. -ShowWindows goes
# back to one console window per task (py.exe), e.g. to watch a bot while debugging.
#
# Registers the Scheduled Tasks below (current user, at logon, no window), e.g.:
#   PolybotDashboards -> scripts\run_dashboards.py     (crypto :5153, command center :5155)
#   PolybotStage0     -> scripts\stage0_collector.py collect
# and removes the retired ones ($retired) if an earlier run registered them.
# Logs land in the repo's logs\ folder: logs\task_<TaskName>.log per task, plus the
# dashboards' own dash_*.log. The tasks run the pythonw.exe found at install time:
# RE-RUN THIS SCRIPT after upgrading or reinstalling Python (3.12 -> 3.13 moves it).
param([switch]$Uninstall, [switch]$ShowWindows)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)

$tasks = @(
    @{ Name = "PolybotDashboards"; Args = "scripts\run_dashboards.py" },
    @{ Name = "PolybotStage0";     Args = "scripts\stage0_collector.py collect" },
    @{ Name = "PolybotPaper";      Args = "scripts\paper_trader.py run" },
    # Watchdog: every 15 min, prove the system is actually WORKING (not merely alive)
    # and restart anything dead. This is the layer that makes breakage self-correcting
    # instead of something you discover days later.
    @{ Name = "PolybotHealth";     Args = "scripts\healthcheck.py --repair --quiet --log --fast";
       Every = 15; LimitMin = 10 },
    # News agent: hourly good-day / cautious-day regime (lib/news_regime.py). Writes
    # data\news_regime.jsonl; the paper trader stamps each entry with it. Runs and
    # exits, so it reads "Ready" between runs - that is normal, like PolybotHealth.
    # A run that never ends used to block every later hourly start (IgnoreNew), so this
    # run-and-exit task gets a real time limit; news_agent.py also ends itself after
    # 15 min, because Windows skips the limit for a run started on demand.
    @{ Name = "PolybotNews";       Args = "scripts\news_agent.py run --quiet";
       Every = 60; LimitMin = 20 },
    # Multi-sleeve forward paper trader (scripts\sleeve_paper.py): pre-registered rules on
    # every sleeve worth watching, same fill gate as PolybotPaper. Long-running, like it.
    @{ Name = "PolybotSleeves";    Args = "scripts\sleeve_paper.py run" },
    # Up/Down alert watcher (scripts\updown_alerts.py): once a minute it looks at the open
    # 15-minute crypto windows and sends a PC pop-up (and a phone push, once
    # `py scripts\updown_alerts.py setup-phone` was run) when its fixed definition of
    # "everything aligned" holds. It only reads and alerts - it never trades.
    # Long-running, like PolybotSleeves.
    @{ Name = "PolybotAlerts";     Args = "scripts\updown_alerts.py run" }
)

# Retired 2026-11-25 (owner decision E). PolybotHermes ran the daily bounded-optimizer
# review, which only ever wrote proposals; `py scripts\hermes.py review` still works by
# hand. A registration left by an earlier install is removed - quietly when there is none.
$retired = @("PolybotHermes")

function Remove-Retired {
    foreach ($name in $retired) {
        if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $name -Confirm:$false -ErrorAction SilentlyContinue
            Write-Host "removed retired task $name"
        }
    }
}

if ($Uninstall) {
    foreach ($t in $tasks) {
        Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false -ErrorAction SilentlyContinue
        Write-Host "removed $($t.Name)"
    }
    Remove-Retired
    exit 0
}

Remove-Retired

# find the python launcher (py.exe) or python.exe
$py = (Get-Command py -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = (Get-Command python -ErrorAction SilentlyContinue).Source }
if (-not $py) { Write-Error "python not found on PATH"; exit 1 }

# windowless: pythonw.exe beside the interpreter py.exe runs (no console window at all)
$pyw = $null
if (-not $ShowWindows) {
    $exe = $null
    try {
        # a native command writing to stderr is a terminating error under EAP=Stop in 5.1
        $ErrorActionPreference = "Continue"
        $exe = (& $py -c "import sys; print(sys.executable)" 2>$null | Select-Object -First 1)
    } catch { $exe = $null } finally { $ErrorActionPreference = "Stop" }
    if ($exe) {
        $cand = Join-Path (Split-Path -Parent $exe.Trim()) "pythonw.exe"
        if (Test-Path $cand) { $pyw = $cand }
    }
    if (-not $pyw) { Write-Warning "pythonw.exe not found - the tasks will open console windows" }
}

Write-Host "repo   : $RepoRoot"
Write-Host "python : $py"
if ($pyw) { Write-Host "hidden : $pyw (output in logs\task_<TaskName>.log)" }

foreach ($t in $tasks) {
    if ($pyw) {
        $action = New-ScheduledTaskAction -Execute $pyw `
            -Argument "scripts\windows\run_hidden.py $($t.Name) $($t.Args)" -WorkingDirectory $RepoRoot
    } else {
        $action = New-ScheduledTaskAction -Execute $py -Argument $t.Args -WorkingDirectory $RepoRoot
    }

    # TWO triggers, because AtLogOn alone is not enough: the doctor caught every task
    # sitting in state "Ready" (i.e. dead) after a process exit, silently stopping data
    # collection. The second trigger re-fires every 10 minutes forever, and
    # -MultipleInstances IgnoreNew makes that a no-op while the task is alive. Net
    # effect: anything that dies is back within 10 minutes, no babysitting.
    $tLogon  = New-ScheduledTaskTrigger -AtLogOn -User $env:UserName
    $everyMin = if ($t.Every) { [int]$t.Every } else { 10 }
    $tRepeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
        -RepetitionInterval (New-TimeSpan -Minutes $everyMin)
    # The long-running bots may run for ever; a run-and-exit task (LimitMin) may not.
    $limit = New-TimeSpan -Days 3650
    if ($t.LimitMin) { $limit = New-TimeSpan -Minutes ([int]$t.LimitMin) }
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
        -ExecutionTimeLimit $limit -MultipleInstances IgnoreNew `
        -StartWhenAvailable
    Register-ScheduledTask -TaskName $t.Name -Action $action -Trigger $tLogon, $tRepeat `
        -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $t.Name
    Write-Host "installed + started $($t.Name)"
}

Write-Host ""
Write-Host "Done. Every task runs now, at every logon, and on its repeat timer if it dies."
Write-Host "  dashboards : http://127.0.0.1:5153 (crypto)  and  http://127.0.0.1:5155 (command center)"
Write-Host "  collector  : py scripts\stage0_collector.py report"
Write-Host "  paper      : py scripts\paper_trader.py report    (forward-only, no real orders)"
Write-Host "  shadow     : py scripts\shadow_book.py report"
Write-Host "  news       : py scripts\news_agent.py status      (report: does caution pay?)"
Write-Host "  sleeves    : py scripts\sleeve_paper.py report     (every sleeve, forward)"
Write-Host "  up or down : py scripts\updown_alerts.py signal     (UP / DOWN / WAIT, right now)"
Write-Host "  alerts     : py scripts\updown_alerts.py status     (phone: setup-phone, then test)"
Write-Host "  status     : Get-ScheduledTask PolybotDashboards,PolybotStage0,PolybotPaper,PolybotSleeves,PolybotAlerts,PolybotNews"
Write-Host "  health     : py scripts\healthcheck.py           (add --repair to fix)"
Write-Host "  diagnose   : py scripts\run_dashboards.py --doctor"
Write-Host "  remove     : rerun this script with -Uninstall"
