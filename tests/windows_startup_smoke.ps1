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
$csvPath = Join-Path $env:TEMP "sql-agent-startup-$runId.csv"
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
    $launcher = Join-Path $junction "启动看板.bat"
    $process = Start-Process -FilePath $env:ComSpec -ArgumentList @("/c", "`"$launcher`"") -PassThru -RedirectStandardOutput $stdout -RedirectStandardError $stderr
    $base = "http://127.0.0.1:8010"
    $ready = $false

    for ($i = 0; $i -lt 60; $i++) {
        if ($process.HasExited) {
            $out = if (Test-Path $stdout) { Get-Content $stdout -Raw } else { "" }
            $err = if (Test-Path $stderr) { Get-Content $stderr -Raw } else { "" }
            throw "Windows launcher exited before the workbench became ready. stdout=$out stderr=$err"
        }
        try {
            $home = Invoke-WebRequest -Uri "$base/" -TimeoutSec 2
            if ($home.StatusCode -eq 200) {
                $ready = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 1
        }
    }
    if (!$ready) {
        $out = if (Test-Path $stdout) { Get-Content $stdout -Raw } else { "" }
        $err = if (Test-Path $stderr) { Get-Content $stderr -Raw } else { "" }
        throw "Windows launcher did not become ready within 60 seconds. stdout=$out stderr=$err"
    }

    foreach ($path in @("/", "/sources", "/settings", "/evaluation", "/static/shell.css")) {
        $response = Invoke-WebRequest -Uri "$base$path" -TimeoutSec 10
        if ($response.StatusCode -ne 200) {
            throw "Unexpected HTTP status $($response.StatusCode) for $path"
        }
    }

    $sources = Invoke-RestMethod -Uri "$base/api/sources" -TimeoutSec 10
    if ($null -ne $sources -and @($sources).Count -ne 0) {
        throw "Fresh startup exposed a non-empty default data source list."
    }

    $settings = Invoke-RestMethod -Uri "$base/api/model-settings" -TimeoutSec 10
    if ($settings.has_api_key) {
        throw "Fresh startup unexpectedly exposed a configured API key."
    }

    $catalog = Invoke-RestMethod -Uri "$base/api/model-catalog" -TimeoutSec 10
    if ($null -ne $catalog.providers -and @($catalog.providers).Count -ne 0) {
        throw "Fresh startup unexpectedly exposed configured model providers."
    }

    [System.IO.File]::WriteAllText(
        $csvPath,
        "group,value`nA,1`nB,2`n",
        [System.Text.UTF8Encoding]::new($false)
    )
    $imported = Invoke-RestMethod -Uri "$base/api/sources/import?filename=windows-smoke.csv" -Method Post -ContentType "application/octet-stream" -InFile $csvPath -TimeoutSec 20
    $sourceId = [string]$imported.id
    if ([string]::IsNullOrWhiteSpace($sourceId)) {
        throw "Windows source import did not return a source ID."
    }

    $profile = Invoke-RestMethod -Uri "$base/api/sources/$sourceId/profile" -TimeoutSec 20
    if (@($profile.tables).Count -ne 1 -or $profile.tables[0].row_count -ne 2) {
        throw "Windows source import/profile smoke test returned an unexpected schema or row count."
    }

    Invoke-RestMethod -Uri "$base/api/sources/$sourceId" -Method Delete -TimeoutSec 10 | Out-Null
    $sourcesAfterDelete = Invoke-RestMethod -Uri "$base/api/sources" -TimeoutSec 10
    if ($null -ne $sourcesAfterDelete -and @($sourcesAfterDelete).Count -ne 0) {
        throw "Windows source deletion did not return the test workspace to an empty state."
    }

    Write-Host "Windows launcher cold-start, Unicode path, page routes, empty default data, model-key boundary, CSV import, profile and deletion smoke test passed."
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
    if (Test-Path -LiteralPath $csvPath) {
        Remove-Item -LiteralPath $csvPath -Force
    }
}
