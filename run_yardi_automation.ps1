$ErrorActionPreference = 'Stop'
$ProjectDirectory = $PSScriptRoot
$PythonExecutable = Join-Path $ProjectDirectory '.venv\Scripts\python.exe'
$Phase1Runner = Join-Path $ProjectDirectory 'weekly_runner.py'
$Phase2Runner = Join-Path $ProjectDirectory 'phase2_rdx.py'
$Phase3Runner = Join-Path $ProjectDirectory 'phase3_reconcile.py'

try {
    Set-Location -LiteralPath $ProjectDirectory

    if (-not (Test-Path -LiteralPath $PythonExecutable -PathType Leaf)) {
        throw "Project virtual environment Python was not found: $PythonExecutable"
    }
    if (-not (Test-Path -LiteralPath $Phase1Runner -PathType Leaf)) {
        throw "Phase 1 runner was not found: $Phase1Runner"
    }
    if (-not (Test-Path -LiteralPath $Phase2Runner -PathType Leaf)) {
        throw "Phase 2 runner was not found: $Phase2Runner"
    }
    if (-not (Test-Path -LiteralPath $Phase3Runner -PathType Leaf)) {
        throw "Phase 3 runner was not found: $Phase3Runner"
    }

    & $PythonExecutable $Phase1Runner
    $Phase1ExitCode = $LASTEXITCODE
    if ($Phase1ExitCode -ne 0) {
        [Console]::Error.WriteLine("Phase 1 failed with exit code {0}; Phases 2 and 3 were not started" -f $Phase1ExitCode)
        exit $Phase1ExitCode
    }

    # First try the saved session headlessly. If navigation/authentication fails,
    # retry visibly so the logged-in desktop user can sign in and resume this run.
    & $PythonExecutable $Phase2Runner
    $Phase2ExitCode = $LASTEXITCODE
    if ($Phase2ExitCode -ne 0) {
        [Console]::Error.WriteLine("Phase 2 could not use the saved session. Opening an interactive browser for sign-in; complete sign-in to continue.")
        & $PythonExecutable $Phase2Runner --login
        $Phase2ExitCode = $LASTEXITCODE
        if ($Phase2ExitCode -ne 0) {
            [Console]::Error.WriteLine("Phase 2 failed with exit code {0}; Phase 3 was not started" -f $Phase2ExitCode)
            exit $Phase2ExitCode
        }
    }

    & $PythonExecutable $Phase3Runner --experimental-matching --apply-high-confidence
    $Phase3ExitCode = $LASTEXITCODE
    if ($Phase3ExitCode -ne 0) {
        [Console]::Error.WriteLine("Phase 3 failed with exit code {0}" -f $Phase3ExitCode)
    }
    exit $Phase3ExitCode
}
catch {
    [Console]::Error.WriteLine("Yardi automation launcher error: {0}" -f $_.Exception.Message)
    exit 1
}
