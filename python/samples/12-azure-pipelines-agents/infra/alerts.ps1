# Creates Azure Monitor log alerts for the ACA Sandboxes pool controller.
# Run in Windows PowerShell (5.1+) after deploy.ps1, with Azure CLI installed and az login completed.
#
#   $env:SUFFIX      = "<your-suffix>"
#   $env:ALERT_EMAIL = "ops@example.com"        # or $env:ALERT_ACTION_GROUP_ID = "<existing action group id>"
#   .\infra\alerts.ps1
#
# Safe to re-run: the action group is created only when missing (an existing one is reused unchanged),
# and the alert rules owned by this script are PUT idempotently with the same names.
# Each log alert rule has a small monthly Azure Monitor charge.
#
# Rules (all query the Function App's Application Insights `traces`):
#   heartbeat        no successful reconciliation for 15 minutes (controller stopped, crashed,
#                    Azure DevOps auth failing, PAT expired, lease stuck)
#   errors           3+ failed reconciliations or queue-API failures in 15 minutes
#   worker-lifetime  the controller still sees a sandbox older than WORKER_ALERT_MINUTES (default 80):
#                    the 75-minute hard cutoff or cleanup did not work (orphan or stuck sandbox)
$ErrorActionPreference = 'Stop'

if (-not (Get-Command az -ErrorAction SilentlyContinue)) {
    throw 'Install Azure CLI first.'
}

# Same az.cmd workaround as deploy.ps1: KQL contains ')' which cmd.exe misparses inside az.cmd.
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
    }
}

function Invoke-Az {
    & $AzExe @AzPrefix @args
    if ($LASTEXITCODE -ne 0) {
        throw "Azure CLI command failed (exit $LASTEXITCODE): $($args[0..1] -join ' ')"
    }
}

# For reads where any failure may be treated as "no value". Do not use it to decide on creating something.
function Get-AzOptional {
    $ErrorActionPreference = 'Continue'
    $out = & $AzExe @AzPrefix @args 2>$null
    if ($LASTEXITCODE -ne 0) { return $null }
    $text = (@($out) -join "`n").Trim()
    if ($text) { return $text }
    return $null
}

function Get-Setting($Name, $Default) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($value)) { return $Default }
    return $value
}

# PUT an ARM resource from a hashtable body (via a temp file, so no quoting of JSON/KQL on the command line).
function Set-ArmResource($Id, $ApiVersion, $Body) {
    $file = [System.IO.Path]::GetTempFileName()
    try {
        $json = $Body | ConvertTo-Json -Depth 20
        [System.IO.File]::WriteAllText($file, $json, (New-Object System.Text.UTF8Encoding($false)))
        Invoke-Az rest --method put --url "https://management.azure.com$($Id)?api-version=$ApiVersion" --body "@$file" -o none
    } finally {
        Remove-Item -LiteralPath $file -Force -ErrorAction SilentlyContinue
    }
}

$Suffix = Get-Setting 'SUFFIX' $null
if (-not $Suffix) { throw 'Set $env:SUFFIX (the deployment suffix used by deploy.ps1).' }
$Rg = Get-Setting 'RG' 'rg-aca-build-agents'
$App = "func-acaado-$Suffix"
$Kv = "kv-acaado-$Suffix"
$WorkerAlertMinutes = [int](Get-Setting 'WORKER_ALERT_MINUTES' '80')
$PatWarnDays = [int](Get-Setting 'PAT_WARN_DAYS' '30')

$Ai = Get-AzOptional resource show -g $Rg -n $App --resource-type Microsoft.Insights/components --query '{id:id, location:location}' -o json
if (-not $Ai) {
    throw "Application Insights component '$App' not found in '$Rg'. Enable Application Insights on the Function App first."
}
$Ai = $Ai | ConvertFrom-Json
Write-Host "Application Insights: $App ($($Ai.location))"

# Action group: reuse a given or existing one; create only when missing.
$ActionGroupId = Get-Setting 'ALERT_ACTION_GROUP_ID' $null
if (-not $ActionGroupId) {
    $AgName = "ag-acaado-$Suffix"
    # List instead of show: a failed read must abort, not recreate the group and replace its receivers.
    $AgNames = @(Invoke-Az monitor action-group list -g $Rg --query '[].name' -o tsv)
    if ($AgNames -contains $AgName) {
        $ActionGroupId = Invoke-Az monitor action-group show -g $Rg -n $AgName --query id -o tsv
        Write-Host "Reusing action group $AgName (receivers unchanged)."
    } else {
        $Email = Get-Setting 'ALERT_EMAIL' $null
        if (-not $Email) { throw 'Set $env:ALERT_EMAIL or $env:ALERT_ACTION_GROUP_ID.' }
        $Sub = Invoke-Az account show --query id -o tsv
        $ActionGroupId = "/subscriptions/$Sub/resourceGroups/$Rg/providers/Microsoft.Insights/actionGroups/$AgName"
        Set-ArmResource $ActionGroupId '2023-01-01' @{
            location   = 'Global'
            properties = @{
                groupShortName = 'acaado'
                enabled        = $true
                emailReceivers = @(@{ name = 'ops-email'; emailAddress = $Email; useCommonAlertSchema = $true })
            }
        }
        Write-Host "Created action group $AgName (the recipient receives a confirmation email)."
    }
}

# Uses the sandbox inventory logged by every pass (also failed ones), not provisioning history, so the
# alert stays active for as long as the sandbox exists.
$WorkerQuery = @"
traces
| extend payload = case(message startswith 'Pool reconciliation: ', substring(message, 21),
                        message startswith 'Reconciliation failed: ', substring(message, 23), '')
| where isnotempty(payload)
| mv-expand line = split(payload, '\n')
| extend e = parse_json(tostring(line))
| where tostring(e.event) == 'inventory' and tolong(e.oldestAgeSeconds) > $($WorkerAlertMinutes * 60)
"@

$Rules = @(
    @{
        Name = 'heartbeat'; Severity = 1; Frequency = 'PT5M'; Window = 'PT15M'
        Operator = 'LessThan'; Threshold = 1
        Display = "ACA pool controller ($Suffix): no successful reconciliation"
        Description = 'No successful pool reconciliation in 15 minutes. Queued jobs are not provisioned and finished workers are not cleaned up. Check the Function App state, Key Vault references, Azure DevOps PAT validity and controller traces.'
        # A lease-busy pass exits successfully without reconciling anything; it is not a heartbeat.
        Query = "traces | where message startswith 'Pool reconciliation: ' and message !contains 'lease-busy'"
    },
    @{
        Name = 'errors'; Severity = 2; Frequency = 'PT5M'; Window = 'PT15M'
        Operator = 'GreaterThan'; Threshold = 2
        Display = "ACA pool controller ($Suffix): repeated reconciliation failures"
        Description = 'Three or more failed reconciliations (reconcile-error, bootstrap-incomplete) or Azure DevOps queue API failures in 15 minutes. Check sanitized controller events.'
        Query = "traces | where message startswith 'Reconciliation failed' or (message startswith 'Pool reconciliation: ' and message has '`"event`": `"queue-unavailable`"')"
    },
    @{
        Name = 'worker-lifetime'; Severity = 2; Frequency = 'PT5M'; Window = 'PT15M'
        Operator = 'GreaterThan'; Threshold = 0
        Display = "ACA pool controller ($Suffix): worker older than $WorkerAlertMinutes minutes"
        Description = "A sandbox created more than $WorkerAlertMinutes minutes ago still exists. The hard lifetime cutoff or cleanup failed; inspect the sandbox group and the agent pool for orphans."
        Query = $WorkerQuery
    }
)

foreach ($r in $Rules) {
    $RuleName = "alert-acaado-$Suffix-$($r.Name)"
    $RuleId = ($Ai.id -replace '/providers/Microsoft\.Insights/components/.*$', '') +
        "/providers/Microsoft.Insights/scheduledQueryRules/$RuleName"
    Set-ArmResource $RuleId '2023-12-01' @{
        location   = $Ai.location
        kind       = 'LogAlert'
        tags       = @{ controller = 'aca-ado-agents' }
        properties = @{
            displayName         = $r.Display
            description         = $r.Description
            severity            = $r.Severity
            enabled             = $true
            evaluationFrequency = $r.Frequency
            windowSize          = $r.Window
            scopes              = @($Ai.id)
            autoMitigate        = $true
            criteria            = @{
                allOf = @(@{
                    query           = $r.Query
                    timeAggregation = 'Count'
                    operator        = $r.Operator
                    threshold       = $r.Threshold
                    failingPeriods  = @{ numberOfEvaluationPeriods = 1; minFailingPeriodsToAlert = 1 }
                })
            }
            actions             = @{ actionGroups = @($ActionGroupId) }
        }
    }
    Write-Host "Alert rule $RuleName configured (severity $($r.Severity))."
}

# PAT expiry: Azure Monitor cannot see Azure DevOps PAT expiry. Report the Key Vault secret expiry
# attribute (metadata only; secret values are never read). Set it to the PAT's expiry date when rotating.
$Secrets = Get-AzOptional keyvault secret list --vault-name $Kv --query "[?name=='ado-controller-pat' || name=='ado-agent-registration-pat'].{name:name, expires:attributes.expires}" -o json
if (-not $Secrets) {
    Write-Warning "Could not list secret metadata in $Kv (needs Key Vault Secrets User/Officer or Reader on secrets)."
} else {
    foreach ($s in ($Secrets | ConvertFrom-Json)) {
        if (-not $s.expires) {
            Write-Warning "Secret '$($s.name)' has no expiry date in Key Vault. Record the PAT expiry: az keyvault secret set-attributes --vault-name $Kv -n $($s.name) --expires <yyyy-mm-ddThh:mm:ssZ>"
            continue
        }
        $days = [math]::Floor(([datetime]::Parse($s.expires).ToUniversalTime() - [datetime]::UtcNow).TotalDays)
        if ($days -lt $PatWarnDays) {
            Write-Warning "Secret '$($s.name)' expires in $days day(s) ($($s.expires)). Rotate the PAT now."
        } else {
            Write-Host "Secret '$($s.name)' expires in $days day(s)."
        }
    }
}
Write-Host 'Done. An expired controller PAT triggers the heartbeat alert; an expired registration PAT triggers the errors alert.'
