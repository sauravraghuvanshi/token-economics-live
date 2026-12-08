#requires -Version 7.4
# Offline integration test: use the real app catalog, but intercept every Azure, Git and HTTP operation.
param([string]$Python = (Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'))
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$scriptPath = Join-Path $PSScriptRoot '..\scripts\activate-luna.ps1'
$sub = '00000000-0000-0000-0000-000000000022'
$accountId = "/subscriptions/$sub/resourceGroups/models/providers/Microsoft.CognitiveServices/accounts/mock"
$siteHost = 'demo-test.azurewebsites.net'
$projectUrl = 'https://mock.services.ai.azure.com/api/projects/demo'
$sha = '2' * 40
$invoke = @{Subscription = $sub; ResourceGroup = 'site'; FoundryResourceGroup = 'models'; WebApp = 'demo-test'; Python = $Python}
Push-Location (Join-Path $PSScriptRoot '..')
try { $workload = & $Python -c 'from app.dataset import WORKLOAD_VERSION; print(WORKLOAD_VERSION)' } finally { Pop-Location }

function Assert($truth, $why) { if (!$truth) { throw $why } }
function Assert-Failure([scriptblock]$run, [string]$pattern) {
    try { $null = & $run } catch {
        if ($_.Exception.Message -like $pattern) { return }
        throw
    }
    throw "Expected a failure matching '$pattern'."
}
function Model($family, $version) { return @{format = 'OpenAI'; name = $family; version = $version} }
function Deployment($name, $family, $version) {
    return @{name = $name; etag = '"first"'; sku = @{name = 'GlobalStandard'; capacity = 9}
        properties = @{model = (Model $family $version); provisioningState = 'Succeeded'}}
}
function Reset-Fixture {
    $script:fixture = @{deployments = @{}; agents = @{}; writes = @(); settingWrites = 0; publicReads = 0; free = 12; capacity = 12; build = $sha
        settings = @{FOUNDRY_PROJECT_ENDPOINT = $projectUrl; FOUNDRY_ENDPOINT = 'https://mock.services.ai.azure.com'
            AZURE_OPENAI_BASE_URL = 'https://mock.openai.azure.com/openai/v1/'; SMALL_DEPLOYMENT = 'gpt-4.1-mini'}
    }
    $fixture.deployments['gpt-6.1-sol'] = Deployment 'gpt-6.1-sol' 'gpt-6.1-sol' '2026-09-29'
    $r = Deployment 'model-router' 'model-router' '2025-11-18'
    $r.properties.routing = @{mode = 'quality'; models = @((Model 'gpt-4.1-mini' '2025-04-14'), (Model 'gpt-6.1-sol' '2026-09-29'))}
    $r.properties.raiPolicyName = 'existing-guardrail'
    $r.tags = @{team = 'demo'}
    $fixture.deployments['model-router'] = $r
}
function Json($data, [int]$code = 200) { return @{StatusCode = $code; Content = (ConvertTo-Json -InputObject $data -Depth 50 -Compress)} }
function git {
    if ('rev-parse' -in $args) { return $sha }
    if ('status' -in $args) { return }
    throw "Unexpected git: $args"
}
function az {
    switch -Regex ($args -join ' ') {
        '^account show ' { return '{"tenant":"test","type":"user"}' }
        '^account get-access-token ' { return 'offline-token' }
        '^webapp show ' { return $siteHost }
        '^cognitiveservices account show ' { return (Json @{id = $accountId; location = 'westus3'}).Content }
        '^webapp config appsettings list ' {
            return (Json @(foreach ($e in $fixture.settings.GetEnumerator()) { @{name = $e.Key; value = $e.Value} })).Content
        }
        '^webapp config appsettings set ' {
            $values = @($args | Where-Object { $_ -like '*=*' })
            Assert ($values.Count -eq 3) 'Expected exactly three settings in one write.'
            foreach ($value in $values) {
                $key, $val = $value -split '=', 2
                Assert ($key -in @('SMALL_DEPLOYMENT', 'SUPPORT_SMALL_DEPLOYMENT', 'SMALL_MODEL_FAMILY')) "Unexpected setting $key."
                $fixture.settings[$key] = $val
            }
            $fixture.settingWrites++
            return
        }
    }
    throw "Unexpected Azure command: $args"
}
function Invoke-WebRequest([uri]$Uri, $Method = 'GET', $Authentication, $Token, $Headers, $Body, $ContentType,
        $TimeoutSec, $MaximumRedirection, [switch]$SkipHttpErrorCheck, $WebSession) {
    if ($Uri.Host -eq $siteHost) {
        Assert (!$Token) 'Operator token sent to public site.'
        $fixture.publicReads++
        if ($Uri.AbsolutePath -eq '/static/build.json') {
            $served = $fixture.build
            if ($fixture.replaceBuild) { $fixture.build = 'a' * 40 }
            return Json @{commit = $served}
        }
        if ($Uri.AbsolutePath -ne '/readyz') { throw "Unexpected public path $Uri" }
        if ($fixture.nextUnauthorized) { return Json @{} 401 }
        if (!$fixture.settingWrites) { return Json @{} 503 }
        $f = $fixture.settings.SMALL_MODEL_FAMILY ?? 'gpt-5.6-luna'
        $receipt = @{model = $f; case = 'mr-01'; mode = 'direct_router'; agent = 'tokecon-support-lever-luna'
            agent_version = '1'; checked_at = '2026-12-08T03:00:00Z'}
        $ready = @{mode = 'live'; workload_version = $workload; support_small_model = $f; invoice_model = $f; small_model_receipt = $receipt}
        if ($fixture.badReady -eq 'invoice') { $ready.invoice_model = 'gpt-4.1-mini' }
        if ($fixture.badReady -eq 'receipt') { $receipt.model = 'gpt-4.1-mini' }
        if ($fixture.badReady -eq 'time') { $receipt.checked_at = 'not a UTC timestamp' }
        return Json $ready
    }
    Assert ($Authentication -eq 'Bearer' -and $Token -and $MaximumRedirection -eq 0) 'Unsafe HTTP authentication.'
    $name = $Uri.Segments[-1]
    if ($Uri.Host -eq 'management.azure.com') {
        switch -Regex ($Uri.AbsolutePath) {
            '/accounts/mock/models$' {
                $catalog = Model 'gpt-6-luna' '2026-09-22'
                $catalog.skus = @(@{name = 'GlobalStandard'; usageName = 'OpenAI.GlobalStandard.shared-test-quota'
                    capacity = @{minimum = 1; maximum = 30; step = 1}})
                return Json @{value = @($catalog)}
            }
            '/modelCapacities$' {
                if ($fixture.denyQuota) { return Json @{error = @{code = 'AuthorizationFailed'}} 403 }
                return Json @{value = @(@{location = 'westus3'; properties = @{skuName = 'GlobalStandard'; availableCapacity = $fixture.capacity; model = (Model 'gpt-6-luna' '2026-09-22')}})}
            }
            '/usages$' { return Json @{value = @(@{name = @{value = 'OpenAI.GlobalStandard.shared-test-quota'}; currentValue = 2; limit = (2 + $fixture.free)})} }
            '/deployments$' { return Json @{value = @($fixture.deployments.Values)} }
            '/deployments/[^/]+$' {
                if ($Method -eq 'GET') {
                    if ($fixture.deployments.ContainsKey($name)) { return Json $fixture.deployments[$name] }
                    return Json @{} 404
                }
                Assert ($Method -eq 'PUT') 'Unexpected ARM write.'
                if ($name -eq 'model-router') {
                    Assert ($Headers['If-Match'] -eq $fixture.deployments[$name].etag) 'Router is not using an ETag.'
                } else {
                    Assert (!$fixture.deployments.ContainsKey($name) -and $Headers['If-None-Match'] -eq '*') 'Not a create-only deployment.'
                }
                $d = $Body | ConvertFrom-Json -AsHashtable
                $d.name = $name; $d.etag = '"second"'; $d.properties.provisioningState = 'Succeeded'
                $fixture.deployments[$name] = $d; $fixture.writes += $name
                return Json $d
            }
        }
    } elseif ($Uri.Host -eq 'mock.services.ai.azure.com') {
        if ($Method -eq 'GET' -and $Uri.AbsolutePath -ceq '/api/projects/demo/agents') {
            if ($fixture.projectNotFound) { return Json @{} 404 }
            return Json @{data = @()}
        }
        if ($Method -eq 'GET' -and $Uri.AbsolutePath -like '/api/projects/demo/agents/*') {
            if ($fixture.agents.ContainsKey($name)) { return Json $fixture.agents[$name] }
            return Json @{} 404
        }
        if ($Method -eq 'POST' -and $Uri.AbsolutePath -ceq '/api/projects/demo/agents') {
            $spec = $Body | ConvertFrom-Json -AsHashtable
            Assert (!$fixture.agents.ContainsKey($spec.name)) 'Would replace an existing agent.'
            $fixture.agents[$spec.name] = @{name = $spec.name; state = 'enabled'; versions = @{latest = @{version = '1'; status = 'active'; definition = $spec.definition}}}
            $fixture.writes += $spec.name
            return Json $fixture.agents[$spec.name] 201
        }
    }
    throw "Unexpected HTTP $Method $Uri"
}
function Start-Sleep {
    if ($fixture.badReady) { $fixture.nextUnauthorized = $true; return }
    throw 'Unexpected polling/sleep in offline fixture.'
}

Reset-Fixture
$fixture.deployments['wrong-version'] = Deployment 'wrong-version' 'gpt-6-luna' '2026-09-01'
$fixture.deployments['routine-west'] = Deployment 'routine-west' 'gpt-5.6-luna' '2026-07-09'
$preview = & $scriptPath @invoke
Assert (($preview -join ' ') -like "*gpt-5.6-luna 2026-07-09*'routine-west'*") 'Did not select the real healthy fallback deployment.'
Assert-Failure { & $scriptPath @invoke -Apply } '*not staged*'
Assert (!$fixture.writes.Count -and !$fixture.publicReads -and !$fixture.settingWrites) 'Preview or a blocked apply performed writes or probed the site.'
$null = & $scriptPath @invoke -Stage
$r = $fixture.deployments['model-router']
Assert ($r.sku.capacity -eq 9 -and $r.properties.raiPolicyName -eq 'existing-guardrail' -and $r.tags.team -eq 'demo' -and $r.properties.routing.mode -eq 'quality') 'Router settings not retained.'
Assert (($r.properties.routing.models.name -join ',') -ceq 'gpt-4.1-mini,gpt-6.1-sol,gpt-5.6-luna') 'Existing router entries lost or incorrectly relabeled.'
Assert ($fixture.agents.Count -eq 6 -and $fixture.writes.Count -eq 7 -and !$fixture.settingWrites -and !$fixture.publicReads) 'Stage crossed the site boundary.'
$null = & $scriptPath @invoke -Stage
Assert ($fixture.writes.Count -eq 7) 'Staging is not idempotent.'
$fixture.deployments['gpt-6-luna'] = Deployment 'gpt-6-luna' 'gpt-6-luna' '2026-09-22'
Assert-Failure { & $scriptPath @invoke -Stage -LunaFamily 'gpt-6-luna' } '*Existing Luna agents*'
Assert ($fixture.writes.Count -eq 7) 'Touched live agents for a conflicting profile.'
$fixture.build = 'a' * 40
Assert-Failure { & $scriptPath @invoke -Apply } '*not serving*'
Assert (!$fixture.settingWrites) 'Switched settings on the wrong release.'
$fixture.build = $sha
$applied = & $scriptPath @invoke -Apply
Assert (($applied -join ' ') -like "*Verified $sha*" -and $fixture.settingWrites -eq 1) 'Apply did not accept pre-switch 503 and verify healthy post-switch probes.'
Assert ($fixture.settings.SMALL_MODEL_FAMILY -ceq 'gpt-5.6-luna' -and $fixture.settings.SMALL_DEPLOYMENT -ceq 'routine-west' -and $fixture.settings.SUPPORT_SMALL_DEPLOYMENT -ceq 'routine-west') 'Lost family or alias in the switch.'
foreach ($fault in @('invoice', 'receipt', 'time')) {
    $fixture.badReady = $fault; $fixture.nextUnauthorized = $false
    Assert-Failure { & $scriptPath @invoke -Apply } '*HTTP 401*'
}
Assert ($fixture.settingWrites -eq 1) 'Idempotent verification restarted the app.'
$fixture.badReady = $null; $fixture.nextUnauthorized = $false; $fixture.replaceBuild = $true
Assert-Failure { & $scriptPath @invoke -Apply } '*not serving*'
$fixture.build = $sha; $fixture.replaceBuild = $false; $fixture.badReady = 'stale'
$fixture.settings.Remove('SMALL_MODEL_FAMILY')
# The mock site still serves the old healthy receipt across a settings change; accepting that stamp would be false green.
Assert-Failure { & $scriptPath @invoke -Apply } '*HTTP 401*'

Reset-Fixture
$profile = @{LunaFamily = 'gpt-6-luna'; LunaDeployment = 'routine-new'; Capacity = 5}
$fixture.projectNotFound = $true
Assert-Failure { & $scriptPath @invoke @profile -Stage } '*HTTP 404*'
$fixture.projectNotFound = $false
$fixture.free = 2
Assert-Failure { & $scriptPath @invoke @profile -Stage } '*free quota*'
$fixture.free = 9; $fixture.capacity = 1
Assert-Failure { & $scriptPath @invoke @profile -Stage } '*free quota*'
$fixture.capacity = 9; $fixture.denyQuota = $true
Assert-Failure { & $scriptPath @invoke @profile -Stage } '*HTTP 403*'
Assert (!$fixture.writes.Count -and !$fixture.settingWrites) 'Wrote on unavailable or unauthorized capacity.'
$fixture.denyQuota = $false
$null = & $scriptPath @invoke @profile -Stage
$luna = $fixture.deployments['routine-new']
Assert ($luna.sku.capacity -eq 5 -and $luna.properties.model.name -ceq 'gpt-6-luna' -and $luna.properties.model.version -ceq '2026-09-22') 'Created the wrong pinned model/capacity.'
Assert (!$fixture.settingWrites -and !$fixture.publicReads) 'Provisioning depended on or changed live readiness.'

Reset-Fixture
$fixture.deployments['gpt-6-luna'] = Deployment 'gpt-6-luna' 'gpt-6-luna' '2026-09-22'
$fixture.deployments['gpt-5.6-luna'] = Deployment 'gpt-5.6-luna' 'gpt-5.6-luna' '2026-07-09'
Assert (((& $scriptPath @invoke) -join ' ') -like '*Selected OpenAI gpt-6-luna *') 'Did not prefer available GPT-6-Luna.'
$fixture.deployments['model-router'].properties.routing.Remove('models')
Assert-Failure { & $scriptPath @invoke -Stage } '*implicit full pool*'
Assert (!$fixture.writes.Count) 'Narrowed the full pool.'
Write-Output 'PASS: offline Luna preview, stage, cutover and refusal paths.'
