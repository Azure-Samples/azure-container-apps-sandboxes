param name string = 'sbg-ado-agents'
param location string = 'swedencentral'
param maxSandboxCount int = 3
resource group 'Microsoft.App/sandboxGroups@2026-02-01-preview' = {
  name: name
  location: location
  identity: { type: 'SystemAssigned' }
  properties: {
    defaultCpu: '4'
    defaultMemory: '8Gi'
    maxSandboxCount: maxSandboxCount
    defaultTimeoutSeconds: 5400
  }
}
output id string = group.id
output principalId string = group.identity.principalId
