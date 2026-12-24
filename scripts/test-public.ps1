param([string]$Mock)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if (!$Mock) {
    if (!$env:GITHUB_ACTIONS) { throw 'Pass -Mock with the matching driver-mock.exe path.' }
    $repo = 'DogDogWoW/game-client-driver'
    $tag = 'v2.0.0'
    $archive = Join-Path $env:RUNNER_TEMP 'driver-mock-windows-x64.zip'
    gh release download $tag --repo $repo --pattern 'driver-mock-windows-x64.zip' --dir $env:RUNNER_TEMP
    gh attestation verify $archive --repo $repo --signer-workflow "$repo/.github/workflows/release.yml" --source-ref "refs/tags/$tag"
    $env:GH_TOKEN = $null
    $folder = Join-Path $env:RUNNER_TEMP 'verified-mock'
    Expand-Archive -LiteralPath $archive -DestinationPath $folder
    $Mock = Join-Path $folder 'driver-mock.exe'
}
$env:GAME_AUTOMATION_DRIVER_MOCK = (Resolve-Path -LiteralPath $Mock).Path
$report = Join-Path $env:TEMP ('framework-tests-' + [guid]::NewGuid().ToString('N') + '.xml')
$env:GAME_AUTOMATION_ROOT = $report + '.runtime'
$env:GAME_AUTOMATION_ACCEPTANCE_ROOT = Join-Path $env:GAME_AUTOMATION_ROOT 'acceptance'
$env:GAME_AUTOMATION_ACCEPTANCE_QWEN_URL = $null
python -B -m pytest -p no:cacheprovider -q -rs --junitxml $report --basetemp ($report + '.work') `
    tests/test_entrypoints.py tests/test_driver_contract.py tests/test_driver_contracts.py `
    tests/test_driver_pipe.py tests/test_multi_instance.py tests/test_business_scenarios.py `
    tests/test_knowledge_provider.py tests/test_version_factory.py tests/test_signal_garden.py `
    tests/test_s9a5_scenarios.py tests/test_s9a5_workflows.py tests/test_xui_snapshot.py `
    tests/test_framework.py tests/test_s9a5_development.py tests/test_dev_feedback.py `
    tests/test_distribution.py tests/test_external.py tests/test_catalog.py
if ($LASTEXITCODE) { throw 'Framework tests failed.' }
[xml]$result = Get-Content -LiteralPath $report -Raw
foreach ($suite in 'DriverPipeTests', 'MultiInstancePipeTests', 'RustMockAcceptance') {
    $cases = @($result.testsuites.testsuite.testcase | Where-Object { $_.classname -like "*.$suite" })
    if (!$cases.Count -or ($cases | Where-Object { $null -ne $_.skipped })) {
        throw "Required Mock checks missing or skipped in $suite"
    }
}
