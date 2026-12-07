#requires -Version 7.4
[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$Subscription,
    [Parameter(Mandatory)][string]$ResourceGroup,
    [Parameter(Mandatory)][string]$WebApp,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_-]*$')][string]$LunaDeployment = 'gpt-6-luna',
    [string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    [switch]$Apply
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$target = @('--subscription', $Subscription.ToString(), '--resource-group', $ResourceGroup, '--name', $WebApp)
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.FullName
$tenant = az account show --subscription $Subscription --query tenantId -o tsv
$hostname = az webapp show @target --query defaultHostName -o tsv
if (!$tenant -or $hostname -notmatch '^[a-z0-9-]+\.azurewebsites\.net$') { throw 'Unexpected app or directory.' }
$site = "https://$hostname"
$revision = git -C $root rev-parse HEAD
$build = Invoke-RestMethod "$site/static/build.json?revision=$revision" -TimeoutSec 20
if ($build.commit -ne $revision) { throw 'Check out the deployed revision before running the cutover.' }
$ready = Invoke-RestMethod "$site/readyz" -TimeoutSec 20
if ($ready.mode -ne 'live' -or !$ready.invoice_model) { throw 'Deploy the invoice-aware web release first.' }

# Only fetch the nonsecret model and project settings used to stage the three new agents.
$filter = "[?name=='FOUNDRY_PROJECT_ENDPOINT' || name=='FRONTIER_DEPLOYMENT' || name=='ROUTER_DEPLOYMENT' || name=='SMALL_DEPLOYMENT' || name=='SUPPORT_SMALL_DEPLOYMENT']"
$settings = @{}
$rows = az webapp config appsettings list @target --query $filter -o json | ConvertFrom-Json
foreach ($row in $rows) { $settings[$row.name] = $row.value }
$project = $settings.FOUNDRY_PROJECT_ENDPOINT
if ($project -notmatch '^https://([a-z0-9-]+)\.services\.ai\.azure\.com/api/projects/[a-z0-9-]+/?$') {
    throw 'The app must point at an Azure Foundry project.'
}
$account = $Matches[1]
$accountId = az cognitiveservices account show --subscription $Subscription -g $ResourceGroup -n $account --query id -o tsv
if (!$accountId) { throw 'Could not resolve the Foundry account in the specified resource group.' }
$routerName = $settings.ROUTER_DEPLOYMENT ?? 'model-router'
$api = '2025-10-01-preview'
function Read-Deployment([string]$name) {
    $url = "https://management.azure.com$accountId/deployments/$([Uri]::EscapeDataString($name))?api-version=$api"
    az rest --subscription $Subscription --method get --url $url -o json | ConvertFrom-Json
}
$luna = Read-Deployment $LunaDeployment
$router = Read-Deployment $routerName
if ($luna.properties.provisioningState -ne 'Succeeded' -or $luna.sku.name -ne 'GlobalStandard' -or
    $luna.properties.model.format -ne 'OpenAI' -or $luna.properties.model.name -ne 'gpt-6-luna' -or
    $luna.properties.model.version -ne '2026-09-22') {
    throw 'Stage GPT-6-Luna 2026-09-22 on Global Standard first. The live settings have not been changed.'
}
$pool = @($router.properties.routing.models | ForEach-Object { "$($_.format):$($_.name):$($_.version)" })
if ($router.properties.provisioningState -ne 'Succeeded' -or $router.properties.model.name -ne 'model-router' -or
    $router.properties.model.version -ne '2025-11-18' -or
    'OpenAI:gpt-6-luna:2026-09-22' -notin $pool -or 'OpenAI:gpt-6.1-sol:2026-09-29' -notin $pool) {
    throw 'Verify the deployed router subset includes Luna and Sol. The live settings have not been changed.'
}
Write-Output "Target: $site ($revision), project: $project. Current support/invoice models: $($ready.support_small_model) / $($ready.invoice_model)."
Write-Output "Stage the Luna support and two invoice agents, verify all definitions, then switch both small-model settings to $LunaDeployment."
if (!$Apply) { Write-Output 'Preview only. No Azure changes made.'; return }

$agents = @('tokecon-support-lever-luna', 'tokecon-invoice-baseline-luna', 'tokecon-invoice-lever-luna')
$envVars = @{ SUPPORT_SMALL_DEPLOYMENT = $LunaDeployment; SMALL_DEPLOYMENT = $LunaDeployment
              FRONTIER_DEPLOYMENT = ($settings.FRONTIER_DEPLOYMENT ?? 'gpt-6.1-sol'); ROUTER_DEPLOYMENT = $routerName }
$saved = @{}
Push-Location $root
try {
    foreach ($key in $envVars.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $envVars[$key])
    }
    $sync = @('-m', 'scripts.sync_agents', '--project-endpoint', $project, '--tenant-id', $tenant)
    foreach ($name in $agents) { & $Python @sync --agent $name --apply }
    & $Python @sync
} finally {
    foreach ($key in $saved.Keys) { [Environment]::SetEnvironmentVariable($key, $saved[$key]) }
    Pop-Location
}
if ($settings.SMALL_DEPLOYMENT -ne $LunaDeployment -or $settings.SUPPORT_SMALL_DEPLOYMENT -ne $LunaDeployment) {
    az webapp config appsettings set @target --settings "SMALL_DEPLOYMENT=$LunaDeployment" "SUPPORT_SMALL_DEPLOYMENT=$LunaDeployment" --output none
}
$deadline = [DateTimeOffset]::UtcNow.AddMinutes(6)
do {
    $response = Invoke-WebRequest "$site/readyz" -SkipHttpErrorCheck -TimeoutSec 20
    if ($response.StatusCode -eq 200) {
        $actual = $response.Content | ConvertFrom-Json
        if ($actual.mode -eq 'live' -and $actual.support_small_model -eq 'gpt-6-luna' -and $actual.invoice_model -eq 'gpt-6-luna') {
            $served = Invoke-RestMethod "$site/static/build.json?revision=$revision" -TimeoutSec 20
            if ($served.commit -ne $revision) { throw 'The live revision changed during verification.' }
            Write-Output "Verified ${revision}: support and invoice readiness both report gpt-6-luna on $site."
            return
        }
    } elseif ($response.StatusCode -notin @(502, 503, 504)) {
        throw "Unexpected readiness HTTP $($response.StatusCode). Check App Service before retrying."
    }
    Start-Sleep -Seconds 10
} while ([DateTimeOffset]::UtcNow -lt $deadline)
throw 'Luna activation was not verified. Inspect signed-in /api/status; restore the prior two model settings if rollback is required.'
