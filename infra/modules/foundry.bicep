param location string
param name string
param privateEndpointSubnetId string
param privateDnsZoneIds array

@description('Create a model deployment. Model, version, SKU and capacity must be verified for the region first.')
param deployModel bool

param deploymentName string
param modelFormat string
param modelName string
param modelVersion string
param deploymentSkuName string
param deploymentCapacity int
param tags object

resource account 'Microsoft.CognitiveServices/accounts@2025-06-01' = {
  name: name
  location: location
  tags: tags
  kind: 'AIServices'
  sku: {
    name: 'S0'
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    customSubDomainName: name
    allowProjectManagement: true
    disableLocalAuth: true
    publicNetworkAccess: 'Disabled'
    networkAcls: {
      defaultAction: 'Deny'
      ipRules: []
      virtualNetworkRules: []
    }
  }
}

resource modelDeployment 'Microsoft.CognitiveServices/accounts/deployments@2025-06-01' = if (deployModel) {
  parent: account
  // ARM still validates names of disabled conditional resources.
  name: empty(deploymentName) ? 'not-deployed' : deploymentName
  sku: {
    name: deploymentSkuName
    capacity: deploymentCapacity
  }
  properties: {
    model: {
      format: modelFormat
      name: modelName
      version: modelVersion
    }
    versionUpgradeOption: 'NoAutoUpgrade'
  }
}

module accountEndpoint 'private-endpoint.bicep' = {
  name: '${name}-account-pe'
  params: {
    name: '${name}-account-pe'
    location: location
    subnetId: privateEndpointSubnetId
    targetResourceId: account.id
    groupId: 'account'
    privateDnsZoneIds: privateDnsZoneIds
    tags: tags
  }
}

output id string = account.id
output name string = account.name
@description('OpenAI-compatible v1 base URL. Requests use the deployment name as the model value.')
output openAiV1Endpoint string = 'https://${account.properties.customSubDomainName}.openai.azure.com/openai/v1/'
output deploymentName string? = deployModel ? modelDeployment.name : null
