# Run in Windows PowerShell (5.1+) with Azure CLI installed and az login completed.
# Requires resource creation and role assignment permissions.
#
# Safe to re-run after a partial failure:
#   - existing resources are validated (location, configuration) and reused, never recreated;
#   - an image tag that already exists in ACR is never rebuilt (tags are immutable;
#     set $env:TAG to a new value to publish a new build);
#   - role assignments are created only when missing;
#   - a RUNNING controller is never stopped unless $env:ALLOW_CONTROLLER_STOP = '1'
#     (drain live jobs first);
#   - app settings are merged, so SANDBOX_DISK_ID set after import is preserved.
$ErrorActionPreference = 'Stop'

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'Install Azure CLI first.'
}

# The Windows az.cmd wrapper re-parses all arguments through cmd.exe inside an IF (...) block,
# so any argument containing ')' without spaces (JMESPath length(...), Key Vault references
# @Microsoft.KeyVault(...)) fails with "... was unexpected at this time". When the MSI install
# is present, call its bundled Python directly, exactly as the CLI's own azps.ps1 wrapper does.
$AzExe = 'az'
$AzPrefix = @()
$AzCmd = Get-Command az -CommandType Application -ErrorAction SilentlyContinue |
    Where-Object { $_.Source -like '*.cmd' } | Select-Object -First 1
if ($AzCmd) {
    $AzPython = Join-Path (Split-Path -Parent $AzCmd.Source) '..\python.exe'
    if (Test-Path -LiteralPath $AzPython -PathType Leaf) {
        $AzExe = (Resolve-Path -LiteralPath $AzPython).Path
        $AzPrefix = @('-IBm', 'azure.cli')
        $env:AZ_INSTALLER = 'MSI'
    } else {
        Write-Warning "Using $($AzCmd.Source); arguments containing ')' may be misparsed by cmd.exe."
    }
}

function Invoke-Az {
    & $AzExe @AzPrefix @args
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI command failed (exit $LASTEXITCODE): $($args[0..1] -join ' ')"
    }
}

# Existence is decided from a successful list, never from a failed 'show': a sign-in, network or
# service error aborts the script instead of looking like a missing resource.
function Test-AzGroup {
    # Explicit -o: with 'core.output=none' configured, a successful call would print nothing.
    $exists = "$(Invoke-Az group exists -n $RG -o tsv)".Trim()
    if ($exists -notin @('true', 'false')) { throw "Unexpected answer from 'az group exists': '$exists'" }
    return ($exists -eq 'true')
}

function Test-AzResource($ResourceType, $ResourceName) {
    if (-not (Test-AzGroup)) { return $false }
    $names = @(Invoke-Az resource list -g $RG --resource-type $ResourceType --query '[].name' -o tsv)
    return ($names -contains $ResourceName)
}

function Get-Setting($Name, $Default) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($value)) { return $Default }
    return $value
}

function Assert-Location($Kind, $Name, $Actual) {
    $normalized = ($Actual -replace '\s', '').ToLowerInvariant()
    if ($normalized -ne $Location) {
        throw "Existing $Kind $Name is in '$Actual', not '$Location'. Check your deployment variables."
    }
}

function Set-RoleAssignment($PrincipalId, $Role, $Scope) {
    $count = Invoke-Az role assignment list --scope $Scope --role $Role --query "length([?principalId=='$PrincipalId'])" -o tsv
    if ([int]$count -gt 0) {
        Write-Host "Role '$Role' already assigned to $PrincipalId"
        return
    }
    # A newly created managed identity can take a while to replicate; retry instead of failing the run.
    $maxAttempts = 8
    for ($attempt = 1; $attempt -le $maxAttempts; $attempt++) {
        & $AzExe @AzPrefix role assignment create --assignee-object-id $PrincipalId --assignee-principal-type ServicePrincipal --role $Role --scope $Scope -o none
        if ($LASTEXITCODE -eq 0) {
            Write-Host "Assigned role '$Role' to $PrincipalId"
            return
        }
        if ($attempt -lt $maxAttempts) {
            Write-Host "Role assignment '$Role' failed (attempt $attempt/$maxAttempts); retrying in 15 seconds..."
            Start-Sleep -Seconds 15
        }
    }
    throw "Could not assign role '$Role' to $PrincipalId at $Scope."
}

function Publish-Image($Registry, $Repository, $Tag, $ContextDir) {
    $repositories = @(Invoke-Az acr repository list -n $Registry -o tsv)
    $tags = @()
    if ($repositories -contains $Repository) {
        $tags = @(Invoke-Az acr repository show-tags -n $Registry --repository $Repository -o tsv)
    }
    if ($tags -ccontains $Tag) {
        Write-Host "Image ${Repository}:$Tag already exists; not rebuilding. Set TAG to publish a new build."
        return
    }
    Write-Host "Building ${Repository}:$Tag from $ContextDir"
    # Build from the image's own directory so Dockerfile and context resolve correctly.
    Push-Location -LiteralPath $ContextDir
    try {
        Invoke-Az acr build -r $Registry -t "${Repository}:$Tag" -f Dockerfile .
    } finally {
        Pop-Location
    }
}

$Suffix = $env:SUFFIX
if ($Suffix -cnotmatch '^[a-z0-9]{5,10}$') {
    throw 'SUFFIX must be 5-10 lowercase alphanumeric characters.'
}
$OrgUrl = $env:ADO_ORG_URL
$PoolId = $env:ADO_POOL_ID
if ($OrgUrl -notmatch '^https://dev\.azure\.com/[^/]+/?$') {
    throw 'Set ADO_ORG_URL to https://dev.azure.com/YOUR-ORG'
}
if ($PoolId -notmatch '^\d+$') {
    throw 'Set ADO_POOL_ID to the numeric organization-level pool ID.'
}

$RG = Get-Setting 'RG' 'rg-aca-build-agents'
$Location = (Get-Setting 'LOCATION' 'swedencentral').ToLowerInvariant()
$SBG = Get-Setting 'SBG' 'sbg-ado-agents'
$Tag = Get-Setting 'TAG' 'v2'
$AuthMode = Get-Setting 'ADO_AUTH_MODE' 'pat'
if ($AuthMode -notin @('pat','managed-identity')) {
    throw 'Invalid ADO_AUTH_MODE'
}
if ($Tag -notmatch '^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$' -or $Tag -eq 'latest') {
    throw 'TAG must be a valid, immutable image tag (not "latest").'
}
$PoolName = Get-Setting 'ADO_POOL_NAME' 'ACA-Sandboxes'
if ($PoolName -match '[
]') {
    throw 'Invalid ADO_POOL_NAME.'
}
# Agent and sandbox names start with this prefix; the controller only touches resources carrying it.
# Do not change it on an existing deployment: workers and the placeholder under the old prefix would be orphaned.
$Prefix = Get-Setting 'CONTROLLER_PREFIX' 'aca-azp'
if ($Prefix -cnotmatch '^[a-z0-9-]{3,30}$') {
    throw 'CONTROLLER_PREFIX must be 3-30 lowercase letters, digits or hyphens.'
}
$MaxSandboxes = Get-Setting 'MAX_SANDBOXES' '3'
if ($MaxSandboxes -notmatch '^[1-9]\d?$') {
    throw 'MAX_SANDBOXES must be an integer from 1 to 99. Keep it at or below your Azure DevOps self-hosted parallel jobs.'
}

$ACR = "acaado$Suffix"
$Storage = "acaadost$Suffix"
$KV = "kv-acaado-$Suffix"
$App = "func-acaado-$Suffix"
$Plan = "plan-acaado-$Suffix"
$AuthSettings = @("ADO_AUTH_MODE=$AuthMode")
if ($AuthMode -eq 'pat') {
    $AuthSettings += "ADO_CONTROLLER_PAT=@Microsoft.KeyVault(SecretUri=https://${KV}.vault.azure.net/secrets/ado-controller-pat/)"
}

# Resolve paths from the script, not the caller's working directory.
$RepoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$AgentDir = Join-Path $RepoRoot 'agent'
$ControllerDir = Join-Path $RepoRoot 'controller'
$BicepFile = Join-Path $PSScriptRoot 'sandbox-group.bicep'

foreach ($File in @(
    (Join-Path $AgentDir 'Dockerfile'),
    (Join-Path $ControllerDir 'Dockerfile'),
    $BicepFile
)) {
    if (-not (Test-Path -LiteralPath $File -PathType Leaf)) {
        throw "Required deployment file not found: $File"
    }
}

Push-Location -LiteralPath $RepoRoot
try {
    $Sub = Invoke-Az account show --query id -o tsv
    Write-Host "Deploying to subscription $Sub in $Location"

    # Pre-flight: never stop a running controller implicitly; it may be supervising live jobs.
    $AppState = $null
    if (Test-AzResource 'Microsoft.Web/sites' $App) {
        $AppState = Invoke-Az functionapp show -g $RG -n $App --query state -o tsv
        if (-not $AppState) { throw "Could not read the state of Function App $App." }
    }
    if ($AppState -eq 'Running' -and $env:ALLOW_CONTROLLER_STOP -ne '1') {
        throw "Function App $App is Running. Drain live jobs, then set `$env:ALLOW_CONTROLLER_STOP = '1' to let this script stop and reconfigure it."
    }

    Invoke-Az provider register --namespace Microsoft.App --wait

    if (Test-AzGroup) {
        Assert-Location 'resource group' $RG (Invoke-Az group show -n $RG --query location -o tsv)
        Write-Host "Reusing existing resource group: $RG"
    } else {
        Invoke-Az group create -n $RG -l $Location -o none
    }

    if (Test-AzResource 'Microsoft.App/sandboxGroups' $SBG) {
        Assert-Location 'sandbox group' $SBG (Invoke-Az resource show -g $RG -n $SBG --resource-type Microsoft.App/sandboxGroups --api-version 2026-02-01-preview --query location -o tsv)
    }
    # Declarative and idempotent: keeps the hard sandbox cap and identity in the desired state.
    Invoke-Az deployment group create -g $RG -n 'sandbox-group' --template-file $BicepFile --parameters "name=$SBG" "location=$Location" "maxSandboxCount=$MaxSandboxes" -o none

    if (Test-AzResource 'Microsoft.ContainerRegistry/registries' $ACR) {
        Assert-Location 'container registry' $ACR (Invoke-Az acr show -g $RG -n $ACR --query location -o tsv)
        Write-Host "Reusing existing container registry: $ACR"
    } else {
        Invoke-Az acr create -g $RG -n $ACR -l $Location --sku Basic --admin-enabled false -o none
    }

    if (Test-AzResource 'Microsoft.Storage/storageAccounts' $Storage) {
        Assert-Location 'storage account' $Storage (Invoke-Az storage account show -g $RG -n $Storage --query location -o tsv)
        Write-Host "Reusing existing storage account: $Storage"
    } else {
        Invoke-Az storage account create -g $RG -n $Storage -l $Location --sku Standard_LRS --allow-blob-public-access false -o none
    }

    # Key Vault create is not safe to call unconditionally on a resumed deployment.
    if (Test-AzResource 'Microsoft.KeyVault/vaults' $KV) {
        $Vault = Invoke-Az keyvault show -g $RG -n $KV -o json | Out-String | ConvertFrom-Json
        Assert-Location 'Key Vault' $KV $Vault.location
        if ($Vault.properties.enableRbacAuthorization -ne $true) {
            throw "Existing Key Vault $KV does not use Azure RBAC. Review its access configuration before continuing."
        }
        Write-Host "Reusing existing Key Vault: $KV"
    } else {
        Invoke-Az keyvault create -g $RG -n $KV -l $Location --enable-rbac-authorization true -o none
    }

    Publish-Image $ACR 'azp-agent' $Tag $AgentDir
    Publish-Image $ACR 'controller' $Tag $ControllerDir

    $AcrId = Invoke-Az acr show -g $RG -n $ACR --query id -o tsv
    $KvId = Invoke-Az keyvault show -g $RG -n $KV --query id -o tsv
    $SbgId = "/subscriptions/$Sub/resourceGroups/$RG/providers/Microsoft.App/sandboxGroups/$SBG"
    $SbgPrincipal = Invoke-Az resource show --ids $SbgId --api-version 2026-02-01-preview --query identity.principalId -o tsv
    if (-not $SbgPrincipal) {
        throw "Sandbox group $SBG has no system-assigned identity; check infra/sandbox-group.bicep deployment."
    }
    Set-RoleAssignment $SbgPrincipal 'AcrPull' $AcrId

    if (Test-AzResource 'Microsoft.Web/serverfarms' $Plan) {
        $PlanInfo = Invoke-Az functionapp plan show -g $RG -n $Plan -o json | Out-String | ConvertFrom-Json
        Assert-Location 'App Service plan' $Plan $PlanInfo.location
        if ($PlanInfo.sku.name -ne 'EP1' -or $PlanInfo.reserved -ne $true) {
            throw "Existing plan $Plan is '$($PlanInfo.sku.name)' (Linux: $($PlanInfo.reserved)), expected Linux EP1. Review it before continuing."
        }
        Write-Host "Reusing existing App Service plan: $Plan"
    } else {
        Invoke-Az functionapp plan create -g $RG -n $Plan -l $Location --sku EP1 --is-linux -o none
    }

    if ($AppState) {
        Write-Host "Reusing existing Function App: $App"
    } else {
        Invoke-Az functionapp create -g $RG -n $App --plan $Plan --storage-account $Storage --functions-version 4 --runtime dotnet-isolated --runtime-version 10 -o none
    }
    # Keep the controller stopped until secrets, disk image and SANDBOX_DISK_ID are in place.
    Invoke-Az functionapp stop -g $RG -n $App -o none

    $Principal = Invoke-Az functionapp identity assign -g $RG -n $App --query principalId -o tsv
    Set-RoleAssignment $Principal 'Container Apps SandboxGroup Data Owner' $SbgId
    Set-RoleAssignment $Principal 'Key Vault Secrets User' $KvId
    Set-RoleAssignment $Principal 'AcrPull' $AcrId

    # Use a JSON file to avoid Windows native-command JSON quote escaping.
    $ConfigFile = [IO.Path]::GetTempFileName()
    try {
        [IO.File]::WriteAllText($ConfigFile, '{"acrUseManagedIdentityCreds":true}')
        Invoke-Az functionapp config set -g $RG -n $App --generic-configurations "@$ConfigFile" -o none
    } finally {
        Remove-Item -LiteralPath $ConfigFile -ErrorAction SilentlyContinue
    }

    Invoke-Az functionapp config container set -g $RG -n $App --image "${ACR}.azurecr.io/controller:$Tag" --registry-server "https://${ACR}.azurecr.io" -o none
    # The app is created as a code app, which adds settings that break a custom container:
    # an Azure Files content share mounted over /home hides the image's /home/site/wwwroot
    # ("0 functions found"). Remove code-deployment settings; only names are queried, never values.
    $CodeOnlySettings = @('WEBSITE_RUN_FROM_PACKAGE', 'WEBSITE_CONTENTAZUREFILECONNECTIONSTRING',
        'WEBSITE_CONTENTSHARE', 'WEBSITE_USE_PLACEHOLDER_DOTNETISOLATED')
    $PresentNames = @(Invoke-Az functionapp config appsettings list -g $RG -n $App --query "[].name" -o tsv)
    $ToDelete = @($CodeOnlySettings | Where-Object { $PresentNames -contains $_ })
    if ($ToDelete.Count -gt 0) {
        Write-Host "Removing code-deployment app settings: $($ToDelete -join ', ')"
        Invoke-Az functionapp config appsettings delete -g $RG -n $App --setting-names @ToDelete -o none
    }
    $Settings = $AuthSettings + @(
        'WEBSITES_ENABLE_APP_SERVICE_STORAGE=false',
        "ADO_ORG_URL=$OrgUrl", "ADO_POOL_ID=$PoolId", "ADO_POOL_NAME=$PoolName",
        "CONTROLLER_PREFIX=$Prefix", "AZURE_SUBSCRIPTION_ID=$Sub", "SANDBOX_RESOURCE_GROUP=$RG",
        "SANDBOX_GROUP=$SBG", "SANDBOX_REGION=$Location", "MAX_SANDBOXES=$MaxSandboxes",
        "AZP_REGISTRATION_PAT=@Microsoft.KeyVault(SecretUri=https://${KV}.vault.azure.net/secrets/ado-agent-registration-pat/)"
    )
    # Tunables: an environment variable wins, then the value already on the app, then this default.
    $Tunables = [ordered]@{
        IDLE_SECONDS         = '300'
        MAX_LIFETIME_SECONDS = '4500'
        SANDBOX_CPU          = '4000m'
        SANDBOX_MEMORY       = '8192Mi'
        EGRESS_MODE          = 'allowlist'
        EGRESS_HOSTS         = 'dev.azure.com,*.dev.azure.com,*.visualstudio.com,*.vsassets.io,*.vsblob.visualstudio.com,*.blob.core.windows.net,*.vstmrblob.vsassets.io,*.nuget.org,nuget.org,*.npmjs.org,npmjs.org,nodejs.org,*.nodejs.org,dot.net,*.dot.net,*.microsoft.com,*.visualstudio.microsoft.com,*.azureedge.net,builds.dotnet.microsoft.com'
    }
    foreach ($Name in $Tunables.Keys) {
        $Override = Get-Setting $Name $null
        if ($Override) {
            $Settings += "$Name=$Override"
        } elseif ($PresentNames -contains $Name) {
            Write-Host "Keeping existing app setting $Name (set `$env:$Name to change it)."
        } else {
            $Settings += "$Name=$($Tunables[$Name])"
        }
    }
    # 'appsettings set' merges: settings not listed here (e.g. SANDBOX_DISK_ID) are kept.
    Invoke-Az functionapp config appsettings set -g $RG -n $App --settings @Settings -o none
    Invoke-Az functionapp stop -g $RG -n $App -o none

    Write-Host @"
Infrastructure ready; controller deliberately stopped pending credentials and disk setup.
Resource group: $RG
Region: $Location
Function: $App
Function managed identity object ID: $Principal
Registry: ${ACR}.azurecr.io
Agent image: ${ACR}.azurecr.io/azp-agent:$Tag
Controller image: ${ACR}.azurecr.io/controller:$Tag
Key Vault: $KV
Sandbox group: $SBG (max $MaxSandboxes sandboxes)
Agent pool: $PoolName (agent prefix $Prefix)
Azure DevOps authentication mode: $AuthMode
Next: configure Key Vault secrets; import disk image; set SANDBOX_DISK_ID; start function.
"@
} finally {
    Pop-Location
}
