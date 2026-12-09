#requires -Version 7.4
<#
.SYNOPSIS
Create a separate GPT-5.6-Luna deployment and its versioned Foundry support agent.
.DESCRIPTION
Preview by default. -Deploy authorizes only the two named test resources. Uses the
operator's existing Azure CLI login and the repo's Python agent schema. No inference.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][guid]$Subscription,
    [Parameter(Mandatory)][ValidateRange(1, 30)][int]$Capacity,
    [ValidatePattern('^[a-zA-Z0-9_().-]+$')][string]$ResourceGroup = 'rg-tokecon-demo',
    [ValidatePattern('^[a-z0-9][a-z0-9-]{0,62}$')][string]$AccountName = 'ai-tokecon-q7yxpkuusfxba',
    [ValidatePattern('^[a-z0-9][a-z0-9-]{0,62}$')][string]$ProjectName = 'token-economics-live',
    [string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'),
    [switch]$Deploy
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
. (Join-Path $PSScriptRoot 'luna-provisioning.ps1')
$root = (Get-Item -LiteralPath $PSScriptRoot).Parent.FullName
$arm = 'https://management.azure.com'
$provider = "$arm/subscriptions/$Subscription/providers/Microsoft.CognitiveServices"
$api = '2024-10-01'
$family = 'gpt-5.6-luna'
$alias = 'tokecon-luna56-test'
$agentName = 'tokecon-routing-luna56-none'

function Get-TestAgentPlan($record) {
    # Use the same support instructions, strict answer schema, ceiling and published effort as the GPT-6-Luna pilot.
    $build = @'
import json, sys
from dataclasses import replace
from app.agents import active_version, budget_catalog
from app.settings import LUNA_VERSIONS, Settings
family, alias, name = sys.argv[1:]
cfg = Settings(_env_file=None, small_model_family=family, support_small_deployment=alias)
spec = replace(budget_catalog(cfg)["support-lever-luna"], name=name,
               description="Token Economics Live | Isolated GPT-5.6-Luna direct latency test.")
record = json.load(sys.stdin)
version = None
if record is not None:
    try:
        version = active_version(record, spec)
        definition = record["versions"]["latest"]["definition"]
        if any(definition.get(k) for k in ("tools", "harness", "structured_inputs", "skills", "toolboxes")):
            raise ValueError(f"{name} has additional agent capabilities.")
    except (KeyError, TypeError, ValueError) as exc:
        sys.exit(f"{exc} Refusing to replace an existing agent.")
print(json.dumps({"modelVersion": LUNA_VERSIONS[family], "activeVersion": version,
                  "create": {"name": name, "description": spec.description, "definition": spec.definition()}}))
'@
    Push-Location $root
    try {
        return (ConvertTo-Json -InputObject $record -Depth 50 -Compress |
            & $Python -c $build $family $alias $agentName | ConvertFrom-Json -AsHashtable)
    } finally { Pop-Location }
}

function Assert-TestDeployment($d) {
    if ($d.name -cne $alias -or !(Test-Deployment $d $family $version) -or $d.sku.capacity -ne $Capacity -or
        $d.properties.versionUpgradeOption -cne 'NoAutoUpgrade') {
        throw "Expected '$alias' to be a healthy, pinned OpenAI $family $version / GlobalStandard deployment with $Capacity units. It will not be resized or replaced."
    }
}

function Wait-ProjectModel {
    $deadline = [DateTimeOffset]::UtcNow.AddMinutes(3)
    do {
        $d = Invoke-Api "$project/deployments/${alias}?api-version=v1" -AllowMissing
        if ($null -ne $d) {
            if ($d.type -cne 'ModelDeployment' -or $d.name -cne $alias -or $d.modelPublisher -ine 'OpenAI' -or
                $d.modelName -cne $family -or $d.modelVersion -cne $version -or $d.sku.name -cne 'GlobalStandard') {
                throw "Foundry project metadata for '$alias' does not match the verified ARM deployment. No agent will be created."
            }
            return
        }
        Start-Sleep 5
    } while ([DateTimeOffset]::UtcNow -lt $deadline)
    throw "ARM deployment '$alias' is ready but not visible in project '$ProjectName'. Inspect the project, then rerun; no agent was created."
}

$identity = az account show --subscription $Subscription --query '{tenant:tenantId,type:user.type}' -o json | ConvertFrom-Json
if (!$identity.tenant -or $identity.type -ne 'user') { throw 'Use an authorized human Azure CLI session on your workstation.' }
$account = az cognitiveservices account show --subscription $Subscription -g $ResourceGroup -n $AccountName `
    --query '{id:id,location:location,domain:properties.customSubDomainName}' -o json | ConvertFrom-Json
if ($account.id -ine "/subscriptions/$Subscription/resourceGroups/$ResourceGroup/providers/Microsoft.CognitiveServices/accounts/$AccountName" -or
    $account.location -ine 'westus3' -or $account.domain -notmatch '^[a-z0-9][a-z0-9-]{0,62}$') {
    throw 'Could not verify the selected West US 3 Foundry account and its subdomain.'
}
$base = "$arm$($account.id)"
$project = "https://$($account.domain).services.ai.azure.com/api/projects/$ProjectName"
$armToken = Get-OperatorToken "$arm/"
$projectToken = Get-OperatorToken 'https://ai.azure.com'
$modelUrl = Get-DeploymentUrl $alias
$agentUrl = "$project/agents/${agentName}?api-version=v1"

$priorAgent = Invoke-Api $agentUrl -AllowMissing
if ($null -eq $priorAgent) { $null = Invoke-Api "$project/agents?api-version=v1&limit=1" }
$plan = Get-TestAgentPlan $priorAgent
$version = $plan.modelVersion
$priorModel = Invoke-Api $modelUrl -AllowMissing
if ($null -eq $priorModel) { Assert-Capacity $family $version } else { Assert-TestDeployment $priorModel }
Write-Output "Target: $($account.id) / $ProjectName. Model: $family $version / GlobalStandard ($Capacity units) as '$alias'. Agent: '$agentName'."
if (!$Deploy) {
    Write-Output "Preview only: deployment $(if ($priorModel) {'reuse'} else {'create'}); agent $(if ($priorAgent) {'reuse'} else {'create'}). Add -Deploy to proceed."
    return
}

if ($null -eq $priorModel) {
    Write-Output "Creating '$alias' and waiting for Azure provisioning..."
    $null = New-PinnedLunaDeployment $modelUrl $family $version
}
Assert-TestDeployment (Invoke-Api $modelUrl)
Wait-ProjectModel
Write-Output "Verified model deployment '$alias' in ARM and Foundry."

$record = Invoke-Api $agentUrl -AllowMissing
if ($null -eq $record) {
    if ($null -ne $priorAgent) { throw "Agent '$agentName' disappeared since preview; refusing to recreate it." }
    Write-Output "Creating Foundry Prompt Agent '$agentName'..."
    $null = Invoke-Api "$project/agents?api-version=v1" 'POST' $plan.create
    $deadline = [DateTimeOffset]::UtcNow.AddMinutes(2)
    do {
        $record = Invoke-Api $agentUrl -AllowMissing
        if ($null -ne $record -and $record.versions.latest.status -notin @('creating', 'pending', 'in_progress')) { break }
        Start-Sleep 3
    } while ([DateTimeOffset]::UtcNow -lt $deadline)
}
$verified = Get-TestAgentPlan $record
if (!$verified.activeVersion) { throw "Could not verify an active version of '$agentName'. Inspect the project before retrying." }
Write-Output "Verified Foundry agent: $agentName v$($verified.activeVersion) -> $alias ($family $version, reasoning=none)."
Write-Output "Project endpoint: $project. No inference was run; the live app, GPT-6-Luna agents and router were not changed."
