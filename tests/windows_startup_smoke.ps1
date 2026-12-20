# Native Windows BAT smoke: synthesize an isolated profile and pick a single
# ephemeral port. Neither the developer data root nor port 8010 is a test input.
$ErrorActionPreference = "Stop"

$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$launcher = @(Get-ChildItem -LiteralPath $repo -File -Filter "*.bat")
if ($launcher.Count -ne 1 -or $launcher[0].FullName -match '["%!\r\n]') {
    throw "Could not identify a safe Windows BAT launcher path."
}
$python = Join-Path $repo ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Project virtual environment is missing: $python"
}
$work = Join-Path $env:TEMP ("datalens-bat-smoke-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work -ErrorAction Stop | Out-Null
$launcherPath = $launcher[0].FullName
$socket = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
try {
    $socket.Start()
    $port = ([Net.IPEndPoint]$socket.LocalEndpoint).Port
} finally {
    $socket.Stop()
}
if ($port -eq 8010 -or $port -lt 1024) { throw "The smoke did not acquire an independent port." }

$clean = @{}
foreach ($key in @("SystemRoot","WINDIR","COMSPEC","SYSTEMDRIVE","PATH")) {
    $value = [Environment]::GetEnvironmentVariable($key)
    if ($value) { $clean[$key] = $value }
}
foreach ($key in @("HOME","USERPROFILE","APPDATA","LOCALAPPDATA","TEMP","TMP","DATALENS_DATA_DIR")) {
    $dir = Join-Path $work $key.ToLowerInvariant()
    New-Item -ItemType Directory -Path $dir -ErrorAction Stop | Out-Null
    $clean[$key] = $dir
}
$clean["DATALENS_WEB_PORT"] = [string]$port
$clean["PYTHON_DOTENV_DISABLED"] = "1"
$clean["PYTHONNOUSERSITE"] = "1"
$clean["PYTHONDONTWRITEBYTECODE"] = "1"
$clean["PYTHONUTF8"] = "1"

function Start-IsolatedProcess([string]$program, [string[]]$arguments, [string]$commandLine = "") {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $program
    $info.WorkingDirectory = $repo
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.Environment.Clear()
    foreach ($key in $clean.Keys) { $info.Environment[$key] = $clean[$key] }
    if ($commandLine) {
        $info.Arguments = $commandLine
    } else {
        foreach ($value in $arguments) { $info.ArgumentList.Add($value) }
    }
    $process = [Diagnostics.Process]::Start($info)
    $process.StandardInput.Close()
    [pscustomobject]@{ Process = $process; Out = $process.StandardOutput.ReadToEndAsync();
                      Err = $process.StandardError.ReadToEndAsync() }
}

function Get-ListenerOwner {
    @(Get-NetTCPConnection -LocalAddress '127.0.0.1' -LocalPort $port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
}

function Test-Descendant([int]$ownerId, [int]$launcherId) {
    for ($i = 0; $i -lt 8 -and $ownerId -gt 0; $i++) {
        if ($ownerId -eq $launcherId) { return $true }
        $entry = Get-CimInstance Win32_Process -Filter "ProcessId = $ownerId" -ErrorAction SilentlyContinue
        if (!$entry) { return $false }
        $ownerId = [int]$entry.ParentProcessId
    }
    return $false
}

function Write-Logs($handle, [string]$name) {
    if ($handle -and $handle.Process.HasExited) {
        $handle.Out.Result | Set-Content -LiteralPath (Join-Path $work "$name.stdout.log") -Encoding UTF8
        $handle.Err.Result | Set-Content -LiteralPath (Join-Path $work "$name.stderr.log") -Encoding UTF8
    }
}

$launch = $null
$probe = $null
try {
    $launch = Start-IsolatedProcess $env:ComSpec @() ('/d /s /c ""' + $launcherPath + '""')
    $timer = [Diagnostics.Stopwatch]::StartNew()
    $owners = @()
    do {
        if ($launch.Process.HasExited) { throw "BAT launcher exited before listening." }
        $owners = @(Get-ListenerOwner)
        if (!$owners.Count) { Start-Sleep -Milliseconds 150 }
    } while (!$owners.Count -and $timer.Elapsed.TotalSeconds -lt 45)
    if ($owners.Count -ne 1 -or -not (Test-Descendant $owners[0] $launch.Process.Id)) {
        throw "The smoke could not establish that the independent port belongs to its BAT process."
    }
    $probe = Start-IsolatedProcess $python @((Join-Path $PSScriptRoot "windows_startup_probe.py"), [string]$port)
    if (!$probe.Process.WaitForExit(90000)) { throw "The isolated launcher probe timed out." }
    if ($probe.Process.ExitCode -ne 0 -or $launch.Process.HasExited) {
        throw "Windows launcher smoke failed."
    }
    if (!(Test-Path -LiteralPath (Join-Path $clean["DATALENS_DATA_DIR"] "query_history.db") -PathType Leaf)) {
        throw "The launcher did not use the synthetic data root."
    }
    Write-Output "Verified loopback launcher on independent port $port; BAT PID $($launch.Process.Id), listener PID $($owners[0])."
    Write-Output $probe.Out.Result.Trim()
} finally {
    foreach ($handle in @($probe, $launch)) {
        if ($handle -and !$handle.Process.HasExited) {
            try { $handle.Process.Kill($true) }
            catch [InvalidOperationException] { if (!$handle.Process.HasExited) { throw } }
            if (!$handle.Process.WaitForExit(8000)) { throw "A smoke-owned process did not exit." }
        }
    }
    Write-Logs $probe "probe"
    Write-Logs $launch "launcher"
    Write-Output "Synthetic logs and isolated data: $work"
    if ($launch) {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $clear = 0
        do {
            if (@(Get-ListenerOwner).Count -eq 0) { $clear++ } else { $clear = 0 }
            if ($clear -lt 2) { Start-Sleep -Milliseconds 150 }
        } while ($clear -lt 2 -and $timer.Elapsed.TotalSeconds -lt 8)
        if ($clear -lt 2) { throw "The smoke port did not become clear." }
    }
}
