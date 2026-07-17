$ErrorActionPreference = "Stop"

$mappings = @(
    @{ Drive = "M:"; Share = "\\192.168.11.152\M-server" },
    @{ Drive = "L:"; Share = "\\192.168.11.152\L-server" },
    @{ Drive = "V:"; Share = "\\192.168.11.152\V-server" }
)

$backburner = "C:\Program Files (x86)\Autodesk\Backburner\server.exe"
$shutdownServer = "C:\serverUtil\shutdownServer.py"
$sleepGuard = "C:\serverUtil\3050-sleep-guard.py"
$serviceLogDir = "C:\serverUtil\logs"

New-Item -ItemType Directory -Path $serviceLogDir -Force | Out-Null

# WindowsAppsの実行エイリアスではなく、実際のPython本体を取得する。
try {
    $python = (& python.exe -c "import sys; print(sys.executable)" | Select-Object -Last 1).Trim()
}
catch {
    throw "Python本体を取得できません。python.exeを通常のPowerShellから実行できるか確認してください。"
}

if (-not $python -or -not (Test-Path -LiteralPath $python)) {
    throw "Python本体が見つかりません: $python"
}

function Remove-NetworkMapping {
    param([string]$Drive)

    # 未接続の場合のnet.exeエラーは無視する。
    cmd.exe /d /c "net use $Drive /delete /y >nul 2>&1" | Out-Null
}

function Wait-HttpStatus {
    param(
        [string]$Url,
        [int]$Attempts = 10
    )

    for ($attempt = 1; $attempt -le $Attempts; $attempt++) {
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            if ($response.StatusCode -eq 200) {
                return $true
            }
        }
        catch {
            # 起動途中の接続失敗は、次の試行まで待つ。
        }

        Start-Sleep -Seconds 1
    }

    return $false
}

if (-not (Test-Path -LiteralPath $backburner)) {
    throw "Backburner Serverが見つかりません: $backburner"
}

foreach ($pythonScript in @($shutdownServer, $sleepGuard)) {
    if (-not (Test-Path -LiteralPath $pythonScript)) {
        throw "Pythonスクリプトが見つかりません: $pythonScript"
    }
}

# Windows起動直後のネットワーク準備を待つ。
$networkReady = $false
for ($attempt = 1; $attempt -le 12; $attempt++) {
    $networkReady = $true

    foreach ($mapping in $mappings) {
        if (-not (Test-Path -LiteralPath $mapping.Share)) {
            $networkReady = $false
            break
        }
    }

    if ($networkReady) {
        break
    }

    Start-Sleep -Seconds 10
}

if (-not $networkReady) {
    throw "ネットワーク共有へ接続できません: 192.168.11.152"
}

$shutdownProcess = $null
$sleepGuardProcess = $null

try {
    Write-Host "Using Python: $python"

    foreach ($mapping in $mappings) {
        # 同じタスクセッションに残っている古い割り当てを解除する。
        Remove-NetworkMapping -Drive $mapping.Drive

        net.exe use $mapping.Drive $mapping.Share /persistent:no
        if ($LASTEXITCODE -ne 0) {
            throw "ネットワークドライブを割り当てられません: $($mapping.Drive) -> $($mapping.Share)"
        }

        if (-not (Test-Path -LiteralPath "$($mapping.Drive)\")) {
            throw "割り当て後のドライブが見つかりません: $($mapping.Drive)"
        }
    }

    # 停止APIとスリープ制御を同じユーザー・同じタスクセッションで起動する。
    $shutdownProcess = Start-Process -FilePath $python -ArgumentList $shutdownServer -WorkingDirectory (Split-Path -Parent $shutdownServer) -RedirectStandardOutput "$serviceLogDir\shutdownServer-stdout.log" -RedirectStandardError "$serviceLogDir\shutdownServer-stderr.log" -WindowStyle Hidden -PassThru
    Write-Host "shutdownServer.py process created (PID: $($shutdownProcess.Id))"
    $shutdownReady = Wait-HttpStatus -Url "http://127.0.0.1:8765/status"
    if ($shutdownProcess.HasExited) {
        throw "shutdownServer.py exited (code: $($shutdownProcess.ExitCode)). Check $serviceLogDir\shutdownServer-stderr.log"
    }
    if (-not $shutdownReady) {
        throw "shutdownServer.py is running, but /status did not return HTTP 200. Check $serviceLogDir\shutdownServer-stderr.log"
    }
    Write-Host "shutdownServer.py HTTP check OK: http://127.0.0.1:8765/status"

    $sleepGuardProcess = Start-Process -FilePath $python -ArgumentList $sleepGuard -WorkingDirectory (Split-Path -Parent $sleepGuard) -RedirectStandardOutput "$serviceLogDir\sleepGuard-stdout.log" -RedirectStandardError "$serviceLogDir\sleepGuard-stderr.log" -WindowStyle Hidden -PassThru
    Start-Sleep -Seconds 2
    if ($sleepGuardProcess.HasExited) {
        throw "3050-sleep-guard.py exited immediately. Check $serviceLogDir\sleepGuard-stderr.log"
    }
    Write-Host "3050-sleep-guard.py started (PID: $($sleepGuardProcess.Id))"

    # Backburnerを同じユーザー・同じタスクセッションで起動する。
    Write-Host "Starting Backburner Server: $backburner"
    Start-Process -FilePath $backburner -Wait
}
finally {
    foreach ($process in @($shutdownProcess, $sleepGuardProcess)) {
        if ($null -ne $process -and -not $process.HasExited) {
            Stop-Process -Id $process.Id -Force
        }
    }

    foreach ($mapping in $mappings) {
        Remove-NetworkMapping -Drive $mapping.Drive
    }
}


