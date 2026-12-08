#requires -Version 7.4
[CmdletBinding(DefaultParameterSetName = 'Preview')]
param(
    [Parameter(Mandatory)][guid]$Subscription,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$ResourceGroup,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$WebApp,
    [string]$FoundryResourceGroup = $ResourceGroup,
    [ValidateSet('gpt-6-luna', 'gpt-5.6-luna')][string]$LunaFamily,
    [ValidatePattern('^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$')][string]$LunaDeployment,
    [Parameter(ParameterSetName = 'Preview')][Parameter(ParameterSetName = 'Stage')]
    [ValidateRange(1, 30)][int]$Capacity,
    [string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    [Parameter(Mandatory, ParameterSetName = 'Stage')][switch]$Stage,
    [Parameter(Mandatory, ParameterSetName = 'Apply')][switch]$Apply
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.FullName
$versions = [ordered]@{'gpt-6-luna' = '2026-09-22'; 'gpt-5.6-luna' = '2026-07-09'}
$sol = 'gpt-6.1-sol'
$api = '2025-10-01-preview'
$arm = 'https://management.azure.com'
$provider = "$arm/subscriptions/$Subscription/providers/Microsoft.CognitiveServices"
$target = @('--subscription', $Subscription.ToString(), '--resource-group', $ResourceGroup, '--name', $WebApp)
$agentNames = @('tokecon-support-baseline', 'tokecon-support-lever', 'tokecon-support-lever-router',
    'tokecon-support-lever-luna', 'tokecon-invoice-baseline-luna', 'tokecon-invoice-lever-luna')

function Get-AppSettings {
    $keys = @('FOUNDRY_PROJECT_ENDPOINT', 'FOUNDRY_ENDPOINT', 'AZURE_OPENAI_BASE_URL', 'FRONTIER_DEPLOYMENT',
        'ROUTER_DEPLOYMENT', 'DECISION_DEPLOYMENT', 'EMBEDDING_DEPLOYMENT', 'SMALL_DEPLOYMENT', 'SUPPORT_SMALL_DEPLOYMENT', 'SMALL_MODEL_FAMILY')
    $filter = '[?' + (($keys | ForEach-Object { "name=='$_'" }) -join ' || ') + ']'
    $settings = @{}
    foreach ($row in (az webapp config appsettings list @target --query $filter -o json | ConvertFrom-Json)) {
        $settings[$row.name] = $row.value
    }
    return $settings
}

function Get-OperatorToken([string]$audience) {
    $token = az account get-access-token --subscription $Subscription --resource $audience --query accessToken -o tsv
    if (!$token) { throw "No signed-in operator token for $audience." }
    return ConvertTo-SecureString $token -AsPlainText -Force
}

function Invoke-Api([string]$url, [string]$method = 'GET', $body, [hashtable]$headers = @{}, [switch]$AllowMissing) {
    # Validate the origin even for service-supplied pagination links. Never forward a bearer on redirect.
    $token = if ($url.StartsWith("$arm/subscriptions/$Subscription/", [StringComparison]::OrdinalIgnoreCase)) { $armToken }
        elseif ($url.StartsWith("$project/agents", [StringComparison]::Ordinal)) { $projectToken }
        else { throw 'Refusing to send credentials outside the selected Azure targets.' }
    $argsHttp = @{ Uri = $url; Method = $method; Authentication = 'Bearer'; Token = $token; Headers = $headers
        MaximumRedirection = 0; SkipHttpErrorCheck = $true; TimeoutSec = 60 }
    if ($null -ne $body) { $argsHttp.Body = ConvertTo-Json -InputObject $body -Depth 50 -Compress; $argsHttp.ContentType = 'application/json' }
    $r = Invoke-WebRequest @argsHttp
    if ($AllowMissing -and $method -eq 'GET' -and $r.StatusCode -eq 404) { return }
    if ($r.StatusCode -notin 200..299) {
        $err = try { ($r.Content | ConvertFrom-Json).error.code } catch { '' }
        throw "$method $(([uri]$url).AbsolutePath): HTTP $($r.StatusCode) $err. No alternate identity or blind retry."
    }
    if ($r.Content) {
        $data = $r.Content | ConvertFrom-Json -AsHashtable
        if ($method -eq 'GET' -and $url.StartsWith("$base/deployments/") -and !$data.etag -and $r.Headers.ETag) {
            $data.etag = @($r.Headers.ETag)[0]
        }
        return $data
    }
}

function Get-ArmList([string]$url) {
    do {
        $page = Invoke-Api $url
        if ($null -eq $page.value) { throw 'ARM did not return a collection; refusing incomplete discovery.' }
        foreach ($row in $page.value) { $row }
        $url = $page.nextLink
    } while ($url)
}

function Get-DeploymentUrl([string]$name) {
    if ($name -notmatch '^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$') { throw "Invalid deployment name '$name'." }
    return "$base/deployments/${name}?api-version=$api"
}

function Test-Model($m, [string]$family, [string]$version) {
    return ($m.format -ceq 'OpenAI' -and $m.name -ceq $family -and $m.version -ceq $version)
}

function Test-Deployment($d, [string]$family, [string]$version) {
    return ($d.properties.provisioningState -eq 'Succeeded' -and $d.properties.deploymentState -ne 'Paused' -and
        $d.sku.name -ceq 'GlobalStandard' -and $d.sku.capacity -gt 0 -and !$d.properties.spilloverDeploymentName -and
        (Test-Model $d.properties.model $family $version))
}

function Test-LunaAlias([string]$name, [string]$family) {
    $label = $name -replace '-\d{4}-\d{2}-\d{2}$', ''
    return ($name -notmatch '^gpt-4\.1(?:$|[-.])' -and ($label -notin $versions.Keys -or $label -ceq $family) -and
        ($label -notin $versions.Keys -or $name -ceq $label -or $name -ceq "$family-$($versions[$family])") -and
        $name -notin @($frontier, $routerName, ($settings.DECISION_DEPLOYMENT ?? 'decision-1.1'), ($settings.EMBEDDING_DEPLOYMENT ?? 'text-embedding-3-small'), 'auto'))
}

function Wait-Deployment([string]$url) {
    $deadline = [DateTimeOffset]::UtcNow.AddMinutes(6)
    do {
        $d = Invoke-Api $url -AllowMissing
        if ($d.properties.provisioningState -eq 'Succeeded') { return $d }
        if ($d.properties.provisioningState -in @('Canceled', 'Failed', 'Deleting', 'Disabled')) {
            throw "Deployment $url is $($d.properties.provisioningState)."
        }
        Start-Sleep 5
    } while ([DateTimeOffset]::UtcNow -lt $deadline)
    throw "Deployment $url did not reach Succeeded. Inspect it before retrying."
}

function Assert-Capacity([string]$family, [string]$version) {
    $region = $account.location
    $models = @(Get-ArmList "$base/models?api-version=2024-10-01" | Where-Object { Test-Model $_ $family $version })
    $sku = @($models.skus | Where-Object name -eq 'GlobalStandard')
    if ($sku.Count -ne 1 -or $models.lifecycleStatus -contains 'Deprecated') { throw "The account catalog does not offer $family $version on GlobalStandard." }
    $limits = $sku[0].capacity
    if (($limits.minimum -and $Capacity -lt $limits.minimum) -or ($limits.maximum -and $Capacity -gt $limits.maximum) -or
        ($limits.step -and (($Capacity - [int]$limits.minimum) % $limits.step)) -or ($limits.allowedValues -and $Capacity -notin $limits.allowedValues)) {
        throw "The account catalog does not allow $Capacity capacity units for $family $version."
    }
    $quotaName = $sku[0].usageName ?? "OpenAI.GlobalStandard.$family"
    $caps = @(Get-ArmList "$provider/modelCapacities?api-version=2024-10-01&modelFormat=OpenAI&modelName=$family&modelVersion=$version" |
        Where-Object { $_.location -eq $region -and $_.properties.skuName -eq 'GlobalStandard' -and (Test-Model $_.properties.model $family $version) })
    $usage = @(Get-ArmList "$provider/locations/$region/usages?api-version=2024-10-01" |
        Where-Object { $_.name.value -eq $quotaName })
    if ($caps.Count -ne 1 -or $usage.Count -ne 1 -or $null -eq $usage[0].currentValue -or $null -eq $usage[0].limit -or
        $caps[0].properties.availableCapacity -lt $Capacity -or ($usage[0].limit - $usage[0].currentValue) -lt $Capacity) {
        throw "Cannot confirm $Capacity GlobalStandard capacity units AND free quota for $family $version in $region. Check Foundry quota/capacity or preview the other approved -LunaFamily; nothing will be resized."
    }
}

function Get-RouterBody($router) {
    # The documented PUT needs a complete writable body. Keep filters, mode, capacity, tags and all pool objects.
    $p = @{} + $router.properties
    foreach ($key in @('provisioningState', 'capabilities', 'rateLimits', 'callRateLimit', 'currentCapacity')) { $p.Remove($key) }
    $p.model = @{} + $p.model
    $p.model.Remove('callRateLimit')
    $p.routing = @{} + $p.routing
    if ($p.scaleSettings) { $p.scaleSettings = @{} + $p.scaleSettings; $p.scaleSettings.Remove('activeCapacity') }
    $body = @{sku = $router.sku; properties = $p}
    if ($null -ne $router.tags) { $body.tags = $router.tags }
    return $body
}

function Get-RouterPlan($router) {
    if (!(Test-Deployment $router 'model-router' '2025-11-18') -or !$router.properties.routing.models) {
        throw 'Need the healthy dedicated GlobalStandard router 2025-11-18 with an explicit deployed subset. Never narrow an implicit full pool; see the operator guide.'
    }
    $body = Get-RouterBody $router
    $add = @()
    foreach ($model in @(@{format = 'OpenAI'; name = $family; version = $version}, @{format = 'OpenAI'; name = $sol; version = '2026-09-29'})) {
        if (!@($body.properties.routing.models | Where-Object { Test-Model $_ $model.name $model.version }).Count) { $add += $model }
    }
    if ($add.Count) {
        if (!$router.etag) { throw 'Router has no ETag for a conditional update. Do not overwrite it.' }
        $body.properties.routing.models = @($body.properties.routing.models) + $add
    }
    return @{body = $body; add = $add}
}

function Get-AgentSnapshot {
    $snapshot = @{}
    foreach ($name in $agentNames) { $snapshot[$name] = Invoke-Api "$project/agents/${name}?api-version=v1" -AllowMissing }
    # Six 404s could also mean the project path itself is wrong. Confirm the collection before planning any writes.
    if (!($snapshot.Values | Where-Object { $null -ne $_ })) { $null = Invoke-Api "$project/agents?api-version=v1&limit=1" }
    return $snapshot
}

function Get-AgentPlan($snapshot) {
    # Reuse the release's actual schemas and active-version verifier. Python does no I/O against Azure.
    $inspect = @'
import json, sys
from app.agents import active_version, catalog
from app.dataset import WORKLOAD_VERSION
from app.settings import Settings
alias, family, sol, router = sys.argv[1:]
cfg = Settings(_env_file=None, small_deployment=alias, support_small_deployment=alias,
               small_model_family=family, frontier_deployment=sol, router_deployment=router)
specs, snapshot = list(catalog(cfg).values()), json.load(sys.stdin)
if (cfg.support_small_model != family or len(specs) != 6 or {s.name for s in specs} != set(snapshot)
        or any(s.deployment != alias for s in specs if s.name.endswith("-luna"))):
    sys.exit("Checkout does not support this Luna profile and its six distinct named agents.")
missing = []
for spec in specs:
    if snapshot[spec.name] is None:
        missing.append(dict(name=spec.name, description=spec.description, definition=spec.definition()))
    else:
        try:
            active_version(snapshot[spec.name], spec)
        except ValueError as exc:
            sys.exit(f"{exc} Existing agents will not be overwritten; inspect this project before staging.")
print(json.dumps(dict(missing=missing, workload=WORKLOAD_VERSION)))
'@
    Push-Location $root
    try { return (ConvertTo-Json -InputObject $snapshot -Depth 50 -Compress | & $Python -c $inspect $alias $family $frontier $routerName | ConvertFrom-Json -AsHashtable) }
    finally { Pop-Location }
}

function Get-Public([string]$path) {
    return Invoke-WebRequest -Uri "$site/${path}?cutover=$([guid]::NewGuid())" -WebSession $webSession `
        -Headers @{'Cache-Control' = 'no-cache'} -MaximumRedirection 0 -SkipHttpErrorCheck -TimeoutSec 20
}

function Get-ReceiptTime([string]$json) {
    $receiptNode = [System.Text.Json.Nodes.JsonNode]::Parse($json)['small_model_receipt']
    if ($receiptNode) {
        $stamp = [string]$receiptNode['checked_at']
        $time = [DateTimeOffset]::MinValue
        if ($stamp -cmatch '(?:Z|\+00:00)$' -and [DateTimeOffset]::TryParse($stamp, [ref]$time)) { return $time }
    }
}

function Assert-Revision {
    $r = Get-Public 'static/build.json'
    if ($r.StatusCode -ne 200 -or ($r.Content | ConvertFrom-Json).commit -cne $revision) {
        throw "The site is not serving $revision. Stage independently, release this commit, then apply."
    }
}

$identity = az account show --subscription $Subscription --query '{tenant:tenantId,type:user.type}' -o json | ConvertFrom-Json
if (!$identity.tenant -or $identity.type -ne 'user') { throw 'Use an authorized human az login session, not a service principal or managed identity.' }
$hostname = az webapp show @target --query defaultHostName -o tsv
if ($hostname -notmatch '^[a-z0-9-]+(?:\.[a-z0-9-]+)?\.azurewebsites\.net$') { throw 'Unexpected App Service hostname.' }
$site = "https://$hostname"
$settings = Get-AppSettings
$project = ([string]$settings.FOUNDRY_PROJECT_ENDPOINT).TrimEnd('/')
if ($project -notmatch '^https://([a-z0-9-]+)\.services\.ai\.azure\.com/api/projects/[a-z0-9][a-z0-9-]{0,62}$') { throw 'Invalid Foundry project endpoint.' }
$accountName = $Matches[1]
if (([string]$settings.FOUNDRY_ENDPOINT).TrimEnd('/') -ne "https://$accountName.services.ai.azure.com" -or
    ([string]$settings.AZURE_OPENAI_BASE_URL).TrimEnd('/') -notin @("https://$accountName.openai.azure.com/openai/v1", "https://$accountName.services.ai.azure.com/openai/v1")) {
    throw 'The project, Foundry and OpenAI app endpoints must identify the same approved account.'
}
$account = az cognitiveservices account show --subscription $Subscription -g $FoundryResourceGroup -n $accountName --query '{id:id,location:location}' -o json | ConvertFrom-Json
if ($account.id -ne "/subscriptions/$Subscription/resourceGroups/$FoundryResourceGroup/providers/Microsoft.CognitiveServices/accounts/$accountName" -or
    $account.location -notmatch '^[a-z0-9]+$') { throw 'Could not verify the targeted Foundry account and region.' }
$base = "$arm$($account.id)"
$armToken = Get-OperatorToken "$arm/"
$projectToken = Get-OperatorToken 'https://ai.azure.com'
$routerName = $settings.ROUTER_DEPLOYMENT ?? 'model-router'
$frontier = $settings.FRONTIER_DEPLOYMENT ?? $sol
if ($routerName -eq 'auto' -or !(Test-Deployment (Invoke-Api (Get-DeploymentUrl $frontier)) $sol '2026-09-29')) {
    throw 'Use a dedicated router and retain the healthy direct GlobalStandard OpenAI gpt-6.1-sol 2026-09-29 deployment.'
}

$deployed = @(Get-ArmList "$base/deployments?api-version=$api")
$snapshot = Get-AgentSnapshot
$bound = @($agentNames | Where-Object { $_.EndsWith('-luna') -and $snapshot[$_] } |
    ForEach-Object { $snapshot[$_].versions.latest.definition.model } | Sort-Object -Unique)
if ($bound.Count -gt 1 -or ($bound.Count -and $LunaDeployment -and $bound[0] -cne $LunaDeployment)) {
    throw "The existing Luna agents use $($bound -join ', '). Do not repoint shared names. Select the compatible profile or stage in a separately approved isolated project."
}
$alias = if ($LunaDeployment) { $LunaDeployment } elseif ($bound.Count) { $bound[0] }
$families = if ($LunaFamily) { $LunaFamily.ToLowerInvariant() } else { $versions.Keys }
$existing = $null
foreach ($candidate in $families) {
    $matchesModel = @($deployed | Where-Object { (!$alias -or $_.name -eq $alias) -and (Test-LunaAlias $_.name $candidate) -and (Test-Deployment $_ $candidate $versions[$candidate]) })
    if (!$matchesModel.Count) { continue }
    $preferred = @($settings.SUPPORT_SMALL_DEPLOYMENT, $settings.SMALL_DEPLOYMENT, $candidate) | Where-Object { $_ -in $matchesModel.name } | Select-Object -First 1
    if ($matchesModel.Count -gt 1 -and !$preferred) { throw "Multiple healthy $candidate aliases. Preview again with an explicit -LunaDeployment." }
    $existing = if ($preferred) { $matchesModel | Where-Object name -eq $preferred | Select-Object -First 1 } else { $matchesModel[0] }
    $family = $candidate
    $alias = $existing.name
    break
}
if (!$existing) {
    if ($bound.Count) { throw "Existing Luna agents use '$alias', not a verified deployment of the requested profile. Refusing to replace or recreate their target." }
    if ($alias -and !$LunaFamily -and $alias -notin $versions.Keys) { throw 'No healthy approved deployment at this alias. Specify -LunaFamily for a new custom name.' }
    $family = if ($LunaFamily) { $LunaFamily.ToLowerInvariant() } elseif ($alias) { $alias } else { 'gpt-6-luna' }
    if (!$alias) { $alias = $family }
    if ($alias -in $deployed.name) { throw "Deployment '$alias' already exists with an unapproved version/SKU/state/profile. It will not be replaced." }
}
if (!(Test-LunaAlias $alias $family)) {
    throw "Refusing misleading or reserved deployment alias '$alias' for $family."
}
$version = $versions[$family]
$smallUrl = Get-DeploymentUrl $alias
$routerUrl = Get-DeploymentUrl $routerName
$router = Invoke-Api $routerUrl
$routerPlan = Get-RouterPlan $router
$agents = Get-AgentPlan $snapshot
Write-Output "Target: $site; project: $project; region: $($account.location). Selected OpenAI $family $version / GlobalStandard as '$alias'."
$pool = $router.properties.routing.models | ForEach-Object { "$($_.format):$($_.name):$($_.version)" }
Write-Output "Router '$routerName': $($router.sku.capacity) units; mode $($router.properties.routing.mode ?? 'balanced'); filter $($router.properties.raiPolicyName ?? '(default)'); current subset [$($pool -join ', ')]."
Write-Output "Current app small/support/family: $($settings.SMALL_DEPLOYMENT) / $($settings.SUPPORT_SMALL_DEPLOYMENT) / $($settings.SMALL_MODEL_FAMILY)."
$modelAction = if ($existing) { 'reuse' } elseif ($Capacity) { "create ($Capacity units)" } else { 'create (capacity not authorized)' }
Write-Output "Small deployment: $modelAction; router additions: [$($routerPlan.add.name -join ', ')]; missing agents: [$($agents.missing.name -join ', ')]."
if (!$existing -and $Capacity) { Assert-Capacity $family $version }
if (!$Stage -and !$Apply) {
    if (!$existing -and !$Capacity) { Write-Output 'Preview again with -Capacity <approved units, 1..30> for the quota and capacity preflight.' }
    Write-Output 'Preview only. -Stage prepares Foundry without switching the site; -Apply switches the released app after successful staging.'
    return
}
if ($Stage) {
    if (!$existing) {
        if (!$Capacity) { throw 'Creating one missing deployment requires -Stage -Capacity <approved units, 1..30>.' }
        if (Invoke-Api $smallUrl -AllowMissing) { throw 'The target deployment appeared since discovery; preview again.' }
        $model = @{format = 'OpenAI'; name = $family; version = $version}
        $null = Invoke-Api $smallUrl 'PUT' @{sku = @{name = 'GlobalStandard'; capacity = $Capacity}; properties = @{model = $model; versionUpgradeOption = 'NoAutoUpgrade'}} @{'If-None-Match' = '*'}
        $existing = Wait-Deployment $smallUrl
    }
    if (!(Test-Deployment (Invoke-Api $smallUrl) $family $version)) { throw 'The staged deployment does not match the approved profile.' }
    if ($routerPlan.add.Count) {
        $current = Invoke-Api $routerUrl
        if ($current.etag -cne $router.etag) { throw 'Router changed since discovery. Preview the new pool before retrying.' }
        $null = Invoke-Api $routerUrl 'PUT' $routerPlan.body @{'If-Match' = $router.etag}
        $updated = Wait-Deployment $routerUrl
        $expected = [System.Text.Json.Nodes.JsonNode]::Parse((ConvertTo-Json $routerPlan.body -Depth 50 -Compress))
        $actual = [System.Text.Json.Nodes.JsonNode]::Parse((ConvertTo-Json (Get-RouterBody $updated) -Depth 50 -Compress))
        if (![System.Text.Json.Nodes.JsonNode]::DeepEquals($expected, $actual)) { throw 'Router readback differs from the planned complete configuration; inspect it before proceeding.' }
    }
    if ((Get-RouterPlan (Invoke-Api $routerUrl)).add.Count) { throw 'The deployed router does not contain both pinned models.' }
    foreach ($agent in $agents.missing) {
        # Create by unique name only. Never POST a version to an existing agent during staging.
        if (Invoke-Api "$project/agents/$($agent.name)?api-version=v1" -AllowMissing) { throw "Agent $($agent.name) appeared since discovery; preview again." }
        $null = Invoke-Api "$project/agents?api-version=v1" 'POST' $agent
    }
    if ((Get-AgentPlan (Get-AgentSnapshot)).missing.Count) { throw 'One or more of the six agents is missing after staging.' }
    Write-Output "Foundry stage verified. No app settings were changed; production cutover is NOT verified. After release run -Apply -LunaFamily $family -LunaDeployment $alias."
    return
}

if (!$existing -or $routerPlan.add.Count -or $agents.missing.Count) { throw 'Foundry is not staged. Review the preview and run -Stage; no app setting was changed.' }
if (!(Test-Deployment (Invoke-Api $smallUrl) $family $version)) { throw 'The selected deployment changed since discovery.' }
$revision = git -C $root rev-parse --verify HEAD
if ($revision -cnotmatch '^[a-f0-9]{40}$' -or (git -C $root status --porcelain -- app scripts\activate-luna.ps1)) { throw 'Apply from a clean checkout of the released code.' }
$webSession = [Microsoft.PowerShell.Commands.WebRequestSession]::new()
Assert-Revision   # A legacy configuration may correctly return 503 until the settings change.
$previousCheck = $null
if ($settings.SMALL_DEPLOYMENT -cne $alias -or $settings.SUPPORT_SMALL_DEPLOYMENT -cne $alias -or $settings.SMALL_MODEL_FAMILY -cne $family) {
    $currentSettings = Get-AppSettings
    foreach ($key in @($settings.Keys) + @($currentSettings.Keys)) { if ($currentSettings[$key] -cne $settings[$key]) { throw "App setting $key changed since discovery. Preview the new target." } }
    $before = Get-Public 'readyz'
    if ($before.StatusCode -eq 200) { $previousCheck = Get-ReceiptTime $before.Content }
    elseif ($before.StatusCode -notin @(502, 503, 504)) { throw "Unexpected pre-switch readiness HTTP $($before.StatusCode). Settings unchanged." }
    az webapp config appsettings set @target --settings "SMALL_DEPLOYMENT=$alias" "SUPPORT_SMALL_DEPLOYMENT=$alias" "SMALL_MODEL_FAMILY=$family" --output none
}
$saved = Get-AppSettings
if ($saved.SMALL_DEPLOYMENT -cne $alias -or $saved.SUPPORT_SMALL_DEPLOYMENT -cne $alias -or $saved.SMALL_MODEL_FAMILY -cne $family) { throw 'App settings readback failed. Do not declare cutover.' }
$deadline = [DateTimeOffset]::UtcNow.AddMinutes(8)
do {
    $r = Get-Public 'readyz'
    if ($r.StatusCode -eq 200) {
        $ready = $r.Content | ConvertFrom-Json
        $receipt = $ready.small_model_receipt
        $checked = Get-ReceiptTime $r.Content
        $agentVersion = $snapshot['tokecon-support-lever-luna'].versions.latest.version
        if ($ready.mode -ceq 'live' -and $ready.workload_version -ceq $agents.workload -and $ready.support_small_model -ceq $family -and $ready.invoice_model -ceq $family -and
            $receipt.model -in @($family, "$family-$version") -and $receipt.case -ceq 'mr-01' -and $receipt.mode -ceq 'direct_router' -and
            $receipt.agent -ceq 'tokecon-support-lever-luna' -and $receipt.agent_version -ceq $agentVersion -and $checked -and (!$previousCheck -or $checked -gt $previousCheck)) {
            Assert-Revision
            Write-Output "Verified $revision on ${site}: live support and invoice probes both report $family ($alias)."
            return
        }
    } elseif ($r.StatusCode -notin @(502, 503, 504)) { throw "Unexpected readiness HTTP $($r.StatusCode). Inspect the site; do not declare cutover." }
    Start-Sleep 10
} while ([DateTimeOffset]::UtcNow -lt $deadline)
throw 'Production cutover NOT verified. Inspect signed-in /api/status and the serving revision. Never fall back to GPT-4.1(-mini).'
