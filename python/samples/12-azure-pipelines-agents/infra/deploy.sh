#!/usr/bin/env bash
# Run from this sample's directory using Bash. Requires Azure CLI and an authorized account.
# Bash alternative to deploy.ps1 with the same steps, but WITHOUT its re-run checks:
# use it for a first deployment only; deploy.ps1 is the validated, resumable path.
set -euo pipefail
: "${SUFFIX:?Unique lowercase alphanumeric suffix, 5-10 chars}"
[[ "$SUFFIX" =~ ^[a-z0-9]{5,10}$ ]]
: "${ADO_ORG_URL:?https://dev.azure.com/your-org}"
: "${ADO_POOL_ID:?Organization-level numeric pool ID}"
RG=${RG:-rg-aca-build-agents}
LOCATION=${LOCATION:-swedencentral}
SBG=${SBG:-sbg-ado-agents}
ACR="acaado${SUFFIX}"
STORAGE="acaadost${SUFFIX}"
KV="kv-acaado-${SUFFIX}"
APP="func-acaado-${SUFFIX}"
PLAN="plan-acaado-${SUFFIX}"
TAG=${TAG:-v2}
ADO_POOL_NAME=${ADO_POOL_NAME:-ACA-Sandboxes}
CONTROLLER_PREFIX=${CONTROLLER_PREFIX:-aca-azp}
[[ "$CONTROLLER_PREFIX" =~ ^[a-z0-9-]{3,30}$ ]]
MAX_SANDBOXES=${MAX_SANDBOXES:-3}
[[ "$MAX_SANDBOXES" =~ ^[1-9][0-9]?$ ]]
ADO_AUTH_MODE=${ADO_AUTH_MODE:-pat}
case "$ADO_AUTH_MODE" in
  pat|managed-identity) ;;
  *) echo 'Invalid ADO_AUTH_MODE' >&2; exit 1 ;;
esac
ADO_AUTH_SETTINGS=("ADO_AUTH_MODE=$ADO_AUTH_MODE")
if [[ "$ADO_AUTH_MODE" == pat ]]; then
  ADO_AUTH_SETTINGS+=("ADO_CONTROLLER_PAT=@Microsoft.KeyVault(SecretUri=https://$KV.vault.azure.net/secrets/ado-controller-pat/)")
fi
SUB=$(az account show --query id -o tsv)
az provider register --namespace Microsoft.App --wait
az group create -n "$RG" -l "$LOCATION" -o none
az deployment group create -g "$RG" --template-file infra/sandbox-group.bicep \
  --parameters name="$SBG" location="$LOCATION" maxSandboxCount="$MAX_SANDBOXES" -o none
az acr create -g "$RG" -n "$ACR" -l "$LOCATION" --sku Basic --admin-enabled false -o none
az storage account create -g "$RG" -n "$STORAGE" -l "$LOCATION" --sku Standard_LRS --allow-blob-public-access false -o none
az keyvault create -g "$RG" -n "$KV" -l "$LOCATION" --enable-rbac-authorization true -o none
(cd agent && az acr build -r "$ACR" -t "azp-agent:$TAG" -f Dockerfile .)
(cd controller && az acr build -r "$ACR" -t "controller:$TAG" -f Dockerfile .)
ACR_ID=$(az acr show -g "$RG" -n "$ACR" --query id -o tsv)
SBG_ID="/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.App/sandboxGroups/$SBG"
SBG_PID=$(az resource show --ids "$SBG_ID" --api-version 2026-02-01-preview --query identity.principalId -o tsv)
az role assignment create --assignee-object-id "$SBG_PID" --assignee-principal-type ServicePrincipal --role AcrPull --scope "$ACR_ID" -o none
az functionapp plan create -g "$RG" -n "$PLAN" -l "$LOCATION" --sku EP1 --is-linux -o none
az functionapp create -g "$RG" -n "$APP" --plan "$PLAN" --storage-account "$STORAGE" --functions-version 4 --runtime dotnet-isolated --runtime-version 10 -o none
az functionapp stop -g "$RG" -n "$APP" -o none
PID=$(az functionapp identity assign -g "$RG" -n "$APP" --query principalId -o tsv)
KV_ID=$(az keyvault show -g "$RG" -n "$KV" --query id -o tsv)
az role assignment create --assignee-object-id "$PID" --assignee-principal-type ServicePrincipal --role 'Container Apps SandboxGroup Data Owner' --scope "$SBG_ID" -o none
az role assignment create --assignee-object-id "$PID" --assignee-principal-type ServicePrincipal --role 'Key Vault Secrets User' --scope "$KV_ID" -o none
az role assignment create --assignee-object-id "$PID" --assignee-principal-type ServicePrincipal --role AcrPull --scope "$ACR_ID" -o none
az functionapp config set -g "$RG" -n "$APP" --generic-configurations '{"acrUseManagedIdentityCreds":true}' -o none
az functionapp config container set -g "$RG" -n "$APP" --image "$ACR.azurecr.io/controller:$TAG" --registry-server "https://$ACR.azurecr.io" -o none
az functionapp config appsettings delete -g "$RG" -n "$APP" --setting-names WEBSITE_RUN_FROM_PACKAGE WEBSITE_CONTENTAZUREFILECONNECTIONSTRING WEBSITE_CONTENTSHARE WEBSITE_USE_PLACEHOLDER_DOTNETISOLATED -o none
az functionapp config appsettings set -g "$RG" -n "$APP" --settings \
  "${ADO_AUTH_SETTINGS[@]}" \
  "ADO_ORG_URL=$ADO_ORG_URL" "ADO_POOL_ID=$ADO_POOL_ID" "ADO_POOL_NAME=$ADO_POOL_NAME" \
  "CONTROLLER_PREFIX=$CONTROLLER_PREFIX" "AZURE_SUBSCRIPTION_ID=$SUB" "SANDBOX_RESOURCE_GROUP=$RG" \
  "SANDBOX_GROUP=$SBG" "SANDBOX_REGION=$LOCATION" "MAX_SANDBOXES=$MAX_SANDBOXES" \
  "IDLE_SECONDS=300" "MAX_LIFETIME_SECONDS=4500" "SANDBOX_CPU=4000m" "SANDBOX_MEMORY=8192Mi" \
  "EGRESS_MODE=allowlist" "WEBSITES_ENABLE_APP_SERVICE_STORAGE=false" \
  'EGRESS_HOSTS=dev.azure.com,*.dev.azure.com,*.visualstudio.com,*.vsassets.io,*.vsblob.visualstudio.com,*.blob.core.windows.net,*.vstmrblob.vsassets.io,*.nuget.org,nuget.org,*.npmjs.org,npmjs.org,nodejs.org,*.nodejs.org,dot.net,*.dot.net,*.microsoft.com,*.visualstudio.microsoft.com,*.azureedge.net,builds.dotnet.microsoft.com' \
  "AZP_REGISTRATION_PAT=@Microsoft.KeyVault(SecretUri=https://$KV.vault.azure.net/secrets/ado-agent-registration-pat/)" -o none
az functionapp stop -g "$RG" -n "$APP" -o none
cat <<OUT
Infrastructure created; controller deliberately stopped pending Azure DevOps credentials and disk setup.
Resource group: $RG
Function: $APP
Function managed identity object ID: $PID
Registry: $ACR.azurecr.io
Agent image: $ACR.azurecr.io/azp-agent:$TAG
Key Vault: $KV
Sandbox group: $SBG
Azure DevOps authentication mode: $ADO_AUTH_MODE
Next: configure pool permissions and Key Vault secrets (README); import disk image; set SANDBOX_DISK_ID; start function.
OUT
