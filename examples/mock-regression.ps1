#Requires -Version 7.3
param(
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$DriverBin
)
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Standard'
$gaPython = (Resolve-Path -LiteralPath $Python).Path
$gaBin = (Resolve-Path -LiteralPath $DriverBin).Path
$gaCtl = Join-Path $gaBin 'game-driverctl.exe'
$gaRoot = Join-Path $env:TEMP ("framework-mock-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $gaRoot | Out-Null
Write-Host "本次运行目录 $gaRoot"
$env:GAME_DRIVER_LOG_DIR = "$gaRoot/driver-logs"
$gaMock = $gaRuntime = $null

function Invoke-MockDriver {
    $reply = & $gaCtl --pid $gaMock.Id @args | ConvertFrom-Json
    if (-not $reply.ok) { throw ($reply | ConvertTo-Json -Depth 20) }
    $reply.result
}

function Invoke-GaCli($command, $request = @{}) {
    $request | ConvertTo-Json -Depth 20 -Compress |
        Set-Content -LiteralPath "$gaRoot/request.json" -Encoding utf8
    $reply = & $gaPython -B -m game_automation_framework.entrypoints.cli $command --request "$gaRoot/request.json" |
        ConvertFrom-Json
    if (-not $reply.ok) { throw ($reply | ConvertTo-Json -Depth 20) }
    $reply.data
}

try {
    $gaMock = Start-Process "$gaBin/driver-mock.exe" -WindowStyle Hidden -PassThru
    $gaPipe = '\\.\pipe\game-driver-' + $gaMock.Id
    for ($i = 0; $i -lt 50; $i++) {
        $gaSessions = & $gaCtl sessions | ConvertFrom-Json
        if ($gaSessions.ok -and $gaPipe -in $gaSessions.result.endpoints) { break }
        Start-Sleep -Milliseconds 100
    }
    if ($gaMock.HasExited -or $gaPipe -notin $gaSessions.result.endpoints) { throw "Mock pipe missing: $gaPipe" }
    $gaInfo = Invoke-MockDriver info
    $gaInstance = (Invoke-MockDriver ping).instanceId
    if ($gaInfo.driver -ne 'mock' -or $gaInfo.build -ne 'fixture-v1' -or -not $gaInstance -or
        'select_character' -notin $gaInfo.actionCapabilities.kind) {
        throw 'Unexpected Mock identity or capabilities'
    }
    $gaSelection = Invoke-MockDriver act '{"action":{"kind":"select_character","name":"Driver QA"}}'
    $gaSelection | Select-Object actionId, status
    $gaReceipt = Invoke-MockDriver action.status (@{actionId = $gaSelection.actionId} | ConvertTo-Json -Compress)
    $gaTown = (Invoke-MockDriver state.read '{"paths":["/scene","/character"]}').values
    if ($gaReceipt.status -ne 'observed' -or $gaTown.'/scene' -ne 'town' -or
        $gaTown.'/character' -ne 'Driver QA') { throw 'Town readback failed' }
    $gaConfig = "$gaRoot/runtime.toml"
    $gaDataRoot = (Join-Path $gaRoot 'resident').Replace('\', '/') | ConvertTo-Json -Compress
    @"
    config_version = "1.0"
    [machine]
    data_root = $gaDataRoot
    [runtime]
    port = 0
    [[targets]]
    environment_id = "mock"
    pipe = '$gaPipe'
    expected_driver = "mock"
    expected_build = "fixture-v1"
"@ | Set-Content -LiteralPath $gaConfig -Encoding utf8

    $env:GAME_AUTOMATION_ENDPOINT_FILE = "$gaRoot/resident/endpoint.json"
    $gaRuntime = Start-Process $gaPython -ArgumentList '-B', '-m', 'game_automation_framework.bootstrap', '--config', ('"{0}"' -f $gaConfig) `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput "$gaRoot/runtime.stdout.log" `
        -RedirectStandardError "$gaRoot/runtime.stderr.log"
    for ($i = 0; $i -lt 100 -and -not (Test-Path -LiteralPath $env:GAME_AUTOMATION_ENDPOINT_FILE); $i++) {
        if ($gaRuntime.HasExited) { break }
        Start-Sleep -Milliseconds 100
    }
    if (-not (Test-Path -LiteralPath $env:GAME_AUTOMATION_ENDPOINT_FILE)) {
        throw "Runtime endpoint missing. See $gaRoot/runtime.stderr.log"
    }
    $gaTarget = (Invoke-GaCli list_targets).targets.target |
        Where-Object { $_.environment_id -eq 'mock' -and $_.client_instance_id -eq $gaInstance }
    if (@($gaTarget).Count -ne 1 -or -not $gaTarget) { throw 'Runtime did not discover this Mock instance' }
    $gaBehavior = @{name = 'ui.set_panel_open'; version = '1.0'}
    $gaCapabilities = Invoke-GaCli get_capabilities @{target = $gaTarget; sections = @('behaviors')}
    if (-not ($gaCapabilities.behaviors | Where-Object {
        $_.name -eq $gaBehavior.name -and $_.version -eq $gaBehavior.version
    })) { throw 'Panel behavior missing' }
    $gaInventory = '{"role":"window","name":"\u80cc\u5305","visible":true}'
    if (@(Invoke-MockDriver ui.find $gaInventory).Count -ne 0) { throw 'Initial panel must be closed' }

    foreach ($gaOpen in @($true, $false)) {
        $gaSubmission = [guid]::NewGuid().ToString('N')
        $gaHandle = Invoke-GaCli start_behavior @{
            submission_id = $gaSubmission; target = $gaTarget; behavior = $gaBehavior
            parameters = @{panel = 'inventory'; open = $gaOpen}; timeout_ms = 5000
        }
        $gaQuery = @{run_id = $gaHandle.run_id; wait_timeout_ms = 1000}
        for ($i = 0; $i -lt 12; $i++) {
            $gaRun = (Invoke-GaCli get_run $gaQuery).run
            if ($gaRun.state -in @('finished', 'interrupted')) { break }
        }
        Write-Host "运行 $($gaRun.run_id)  状态 $($gaRun.state)  模型调用 $($gaRun.model_call_count)"
        $gaEffect = $gaRun.action_result.effects | Where-Object { $_.kind -eq 'ui_panel' }
        if ($gaRun.state -ne 'finished' -or $gaRun.action_result.status -ne 'succeeded' -or
            $gaRun.model_call_count -ne 0 -or $gaEffect.open -ne $gaOpen) { throw 'Runtime panel assertion failed' }
        $gaCount = @(Invoke-MockDriver ui.find $gaInventory).Count
        Write-Host "可见背包窗口 $gaCount"
        if ($gaCount -ne [int]$gaOpen) { throw 'Independent panel readback failed' }
    }
    Write-Host '验证通过。已进入城镇，背包窗口读数依次为 1 和 0，模型调用次数为 0。'
} finally {
    foreach ($child in @($gaRuntime, $gaMock)) {
        if ($null -eq $child) { continue }
        if (!$child.HasExited) {
            $child.Kill($true)
            $child.WaitForExit()
        }
        $child.Dispose()
    }
}
