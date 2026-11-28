#Requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('Both', 'Host', 'Client')][string]$Mode = 'Both',
    [string]$ApolloConfig,
    [string]$ApolloService,
    [string]$Settings
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$cli = Join-Path $root 'apollo_warp\cli.py'
$state = if ($env:APOLLO_WARP_STATE_DIR) { $env:APOLLO_WARP_STATE_DIR } else { Join-Path $env:LOCALAPPDATA 'ApolloWarp' }
$installHost = $Mode -ne 'Client'
$installClient = $Mode -ne 'Host'
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($user)
if ($installHost -and -not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this installer as administrator in the Windows account that will host the desktop.'
}

function Invoke-Native {
    param([string]$Exe, [string[]]$Arguments)
    & $Exe @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Exe failed with exit code $LASTEXITCODE." }
}

function Install-Package {
    param([string]$Id)
    $winget = (Get-Command winget.exe -ErrorAction Stop).Source
    Invoke-Native $winget @('install', '--id', $Id, '--exact', '--source', 'winget',
        '--accept-source-agreements', '--accept-package-agreements')
}

function Find-Executable {
    param([string[]]$Candidates)
    $Candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
}

$launcher = Get-Command py.exe -ErrorAction SilentlyContinue
if ($launcher) {
    $python = & $launcher.Source -3 -c 'import sys; assert sys.version_info >= (3,9); print(sys.executable)'
} else {
    $pythonCommand = (Get-Command python.exe -ErrorAction Stop).Source
    $python = & $pythonCommand -c 'import sys; assert sys.version_info >= (3,9); print(sys.executable)'
}
if ($LASTEXITCODE -ne 0 -or -not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Install a native Windows Python 3.9+ and rerun.'
}
$frameworkRoot = Join-Path $env:WINDIR 'Microsoft.NET'
$csc = Find-Executable @(
    "$frameworkRoot\Framework64\v4.0.30319\csc.exe",
    "$frameworkRoot\Framework\v4.0.30319\csc.exe"
)


$null = New-Item -ItemType Directory -Force -Path $state
$display = Join-Path $state 'ApolloWarpWinDisplay.exe'
$overlay = Join-Path $state 'ApolloWarpWinOverlay.exe'
$references = @('/reference:System.Windows.Forms.dll', '/reference:System.Drawing.dll')
# Compile a fresh pair before replacing any installed executables.
$stage = Join-Path $state ('build-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $stage
try {
    $stagedDisplay = Join-Path $stage 'ApolloWarpWinDisplay.exe'
    $stagedOverlay = Join-Path $stage 'ApolloWarpWinOverlay.exe'
    $bundleDisplay = Join-Path $root 'ApolloWarpWinDisplay.exe'
    $bundleOverlay = Join-Path $root 'ApolloWarpWinOverlay.exe'
    if ((Test-Path -LiteralPath $bundleDisplay) -and (Test-Path -LiteralPath $bundleOverlay)) {
        Copy-Item -LiteralPath $bundleDisplay -Destination $stagedDisplay
        Copy-Item -LiteralPath $bundleOverlay -Destination $stagedOverlay
    } else {
        if (-not $csc) { throw 'Windows .NET Framework csc.exe was not found.' }
        Invoke-Native $csc (@('/nologo', '/target:exe', '/codepage:65001', "/out:$stagedDisplay",
        (Join-Path $root 'src\ApolloWarpWinDisplay.cs')) + $references)
        Invoke-Native $csc (@('/nologo', '/target:winexe', '/codepage:65001', "/out:$stagedOverlay",
            '/reference:System.Web.Extensions.dll', (Join-Path $root 'src\ApolloWarpWinOverlay.cs')) + $references)
    }
    if ($installClient) {
        Get-Process -Name ApolloWarpWinOverlay -ErrorAction SilentlyContinue |
            Where-Object { $_.Path -eq $overlay -and $_.SessionId -eq (Get-Process -Id $PID).SessionId } |
            ForEach-Object {
                if (-not $_.CloseMainWindow() -or -not $_.WaitForExit(5000)) {
                    throw 'Close the running ApolloWarp overlay from its tray menu and rerun.'
                }
            }
        Move-Item -LiteralPath $stagedOverlay -Destination $overlay -Force
    }
    if ($installHost) { Move-Item -LiteralPath $stagedDisplay -Destination $display -Force }
} finally {
    Remove-Item -LiteralPath $stage -Recurse -Force
}

if ($installHost) {
    $programRoots = @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramW6432) |
        Where-Object { $_ } | Select-Object -Unique
    $apolloCandidates = @($programRoots | ForEach-Object {
        Join-Path $_ 'Apollo\sunshine.exe'
        Join-Path $_ 'Apollo\Apollo.exe'
    })
    $apollo = Find-Executable $apolloCandidates
    if (-not $apollo -and -not $ApolloConfig) {
        Install-Package 'ClassicOldSong.Apollo'
        $apollo = Find-Executable $apolloCandidates
    }
    if (-not $ApolloConfig) {
        if (-not $apollo) { throw 'Apollo config location could not be detected. Supply -ApolloConfig.' }
        $ApolloConfig = Join-Path (Split-Path $apollo) 'config'
    }

    $services = @(Get-Service | Where-Object { $_.Name -match '^Apollo(?:Service|Svc)?$' })
    if (-not $ApolloService) {
        if ($services.Count -ne 1) { throw 'Identify the Windows Apollo service and supply -ApolloService.' }
        $ApolloService = $services[0].Name
    }
    if ($ApolloService -notmatch '^[A-Za-z0-9_.-]+$') { throw 'Invalid Apollo service name.' }
    $null = Get-Service -Name $ApolloService

    $driver = Get-PnpDevice -PresentOnly |
        Where-Object { $_.FriendlyName -match 'SudoVDA' -or $_.InstanceId -match 'SudoVDA' }
    if (-not ($driver | Where-Object { $_.Status -eq 'OK' })) {
        Write-Warning 'SudoVDA is not reported ready. Check the Apollo installer driver option and reboot if requested before testing virtual displays.'
    }

    $configPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($ApolloConfig)
    $settingsPath = Join-Path $state 'agent.json'
    $agent = [ordered]@{}
    if ($Settings) {
        $source = (Resolve-Path -LiteralPath $Settings).Path
    } else {
        $source = $settingsPath
    }
    if (Test-Path -LiteralPath $source -PathType Leaf) {
        (Get-Content -LiteralPath $source -Raw | ConvertFrom-Json).PSObject.Properties |
            ForEach-Object { $agent[$_.Name] = $_.Value }
    }
    $agent['apollo_service'] = $ApolloService
    $agent | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $settingsPath -Encoding UTF8
    $provision = @($cli, '--state-dir', $state, 'provision-host', $configPath)
    # Preserve an existing Apollo account and pairing state.
    $conf = Join-Path $configPath 'sunshine.conf'
    if ($agent['username'] -and $agent['password'] -and -not (Test-Path -LiteralPath $conf)) {
        $provision += @('--settings', $settingsPath)
    }
    Invoke-Native $python $provision
    Restart-Service -Name $ApolloService

    $taskName = 'ApolloWarpAgent'
    $task = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    if ($task -and $task.State -eq 'Running') { Stop-ScheduledTask -TaskName $taskName }
    $argsLine = ('"{0}" --state-dir "{1}" serve-agent --settings "{2}" --display-helper "{3}"' -f
        $cli, $state, $settingsPath, $display)
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
    $taskExe = if (Test-Path -LiteralPath $pythonw) { $pythonw } else { $python }
    $action = New-ScheduledTaskAction -Execute $taskExe -Argument $argsLine -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
    $taskUser = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Highest
    $options = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    $null = Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
        -Principal $taskUser -Settings $options -Force
    Start-ScheduledTask -TaskName $taskName
    $token = (Get-Content -LiteralPath $settingsPath -Raw | ConvertFrom-Json).token
    for ($attempt = 0; $attempt -lt 15; $attempt++) {
        try {
            $null = Invoke-RestMethod -Uri 'http://127.0.0.1:28495/api/status' -Headers @{ 'X-Warp-Token' = $token } -TimeoutSec 1
            break
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if ($attempt -eq 15) { throw "Agent did not answer on port 28495. Check the task and $state\agent.log." }
}

if ($installClient) {
    $moonlight = & $python -c 'import sys; sys.path.insert(0, sys.argv[1]); from apollo_warp.client import moonlight_command; print(moonlight_command()[0])' $root
    if ($LASTEXITCODE -ne 0) { throw 'Could not detect Moonlight.' }
    if (-not (Test-Path -LiteralPath $moonlight -PathType Leaf) -and
        -not (Get-Command $moonlight -ErrorAction SilentlyContinue)) {
        Install-Package 'MoonlightGameStreamingProject.Moonlight'
    }
    Invoke-Native $python @($cli, 'configure-client')
    $programs = [Environment]::GetFolderPath('Programs')
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $programs 'ApolloWarp.lnk'))
    $shortcut.TargetPath = $overlay
    $shortcut.Arguments = '"{0}" "{1}"' -f $python, $cli
    $shortcut.WorkingDirectory = $root
    $shortcut.Save()
    Write-Host 'Open ApolloWarp from the Start menu to show the W button and tray icon.'
}
