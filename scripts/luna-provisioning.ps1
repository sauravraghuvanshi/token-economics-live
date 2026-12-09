#requires -Version 7.4
# Shared by the two operator entry points, which establish the subscription, account and project before use.
function Get-OperatorToken([string]$audience) {
    $token = az account get-access-token --subscription $Subscription --resource $audience --query accessToken -o tsv
    if (!$token) { throw "No signed-in operator token for $audience." }
    return ConvertTo-SecureString $token -AsPlainText -Force
}

function Invoke-Api([string]$url, [string]$method = 'GET', $body, [hashtable]$headers = @{}, [switch]$AllowMissing) {
    # Validate pagination links too. Project deployment metadata is read-only.
    $token = if ($url.StartsWith("$arm/subscriptions/$Subscription/", [StringComparison]::OrdinalIgnoreCase)) { $armToken }
        elseif ($url.StartsWith("$project/agents/", [StringComparison]::Ordinal) -or
                $url.StartsWith("$project/agents?", [StringComparison]::Ordinal) -or
                ($method -eq 'GET' -and $url.StartsWith("$project/deployments/", [StringComparison]::Ordinal))) { $projectToken }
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
        if ($null -ne $data) { return $data }
    }
    if ($method -eq 'GET') { throw "Empty GET response from $(([uri]$url).AbsolutePath); cannot verify the resource." }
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
    if ($caps.Count -ne 1 -or $null -eq $caps[0].properties.availableCapacity -or $usage.Count -ne 1 -or
        $null -eq $usage[0].currentValue -or $null -eq $usage[0].limit -or
        $caps[0].properties.availableCapacity -lt $Capacity -or ($usage[0].limit - $usage[0].currentValue) -lt $Capacity) {
        throw "Cannot confirm $Capacity GlobalStandard capacity units AND free quota for $family $version in $region. Nothing will be resized."
    }
}

function New-PinnedLunaDeployment([string]$url, [string]$family, [string]$version) {
    if (Invoke-Api $url -AllowMissing) { throw 'The target deployment appeared since discovery; preview again.' }
    $model = @{format = 'OpenAI'; name = $family; version = $version}
    $null = Invoke-Api $url 'PUT' @{sku = @{name = 'GlobalStandard'; capacity = $Capacity}; properties = @{model = $model; versionUpgradeOption = 'NoAutoUpgrade'}} @{'If-None-Match' = '*'}
    return Wait-Deployment $url
}
