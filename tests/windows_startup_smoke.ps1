$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
# This test deliberately removes generated runtime data. Never run it
# against a developer's checkout outside the GitHub Actions workspace.
if ($env:GITHUB_ACTIONS -ne "true" -or [string]::IsNullOrWhiteSpace($env:GITHUB_WORKSPACE)) {
    throw "Launcher smoke test is CI-only; it removes generated data."
}
$workspaceRoot = (Resolve-Path -LiteralPath $env:GITHUB_WORKSPACE).Path
if ($repoRoot -ne $workspaceRoot) {
    throw "Refusing to clean data outside GITHUB_WORKSPACE."
}
$dataDir = Join-Path $repoRoot "data"
$venvPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
$runId = [Guid]::NewGuid().ToString("N")
$junction = Join-Path $env:TEMP "SQL Analyst 工作台 $runId"
$stdout = Join-Path $env:TEMP "sql-agent-launcher-$runId.stdout.log"
$stderr = Join-Path $env:TEMP "sql-agent-launcher-$runId.stderr.log"
$process = $null

if (!(Test-Path -LiteralPath $venvPython)) {
    throw "Project virtual environment is missing: $venvPython"
}

# CI workspace only: prove that a fresh launch does not expose bundled business data.
if (Test-Path -LiteralPath $dataDir) {
    Remove-Item -LiteralPath $dataDir -Recurse -Force
}
if (Test-Path -LiteralPath $junction) {
    throw "Unexpected existing launcher junction: $junction"
}

cmd /c "mklink /J `"$junction`" `"$repoRoot`"" | Out-Null
if ($LASTEXITCODE -ne 0 -or !(Test-Path -LiteralPath $junction)) {
    throw "Could not create a Unicode/space-containing Windows junction for launcher validation."
}

try {
    $launcher = Join-Path $junction "启动工作台.bat"
    $process = Start-Process -FilePath $env:ComSpec -ArgumentList @("/c", "`"$launcher`"") -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    # Use the same HTTP client as the application tests; no PowerShell HTML
    # parsing or ambient proxy settings are needed to check a loopback API.
    & $venvPython (Join-Path $PSScriptRoot "windows_startup_probe.py")
    if ($LASTEXITCODE -ne 0 -or $process.HasExited) {
        $out = if (Test-Path $stdout) { Get-Content $stdout -Raw } else { "" }
        $err = if (Test-Path $stderr) { Get-Content $stderr -Raw } else { "" }
        throw "Windows launcher smoke failed. stdout=$out stderr=$err"
    }
}
finally {
    if ($process -and !$process.HasExited) {
        taskkill.exe /PID $process.Id /T /F | Out-Null
    }
    if (Test-Path -LiteralPath $dataDir) {
        Remove-Item -LiteralPath $dataDir -Recurse -Force
    }
    if (Test-Path -LiteralPath $junction) {
        cmd /c rmdir "$junction" | Out-Null
    }
}
