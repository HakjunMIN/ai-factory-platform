param location string
param name string
param privateEndpointSubnetId string
param acrPrivateDnsZoneId string

@description('Principal ID of the AKS kubelet identity that pulls workload images.')
param kubeletPrincipalId string

@description('Empty keeps public network access disabled. Otherwise only these CIDRs reach the public endpoint.')
param allowedIpRanges array

param tags object

var acrPullRoleId = '7f951dda-4ed3-4680-a7ca-43fe172d538d'

resource registry 'Microsoft.ContainerRegistry/registries@2025-04-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: 'Premium'
  }
  properties: {
    adminUserEnabled: false
    anonymousPullEnabled: false
    dataEndpointEnabled: false
    networkRuleBypassOptions: 'None'
    publicNetworkAccess: empty(allowedIpRanges) ? 'Disabled' : 'Enabled'
    networkRuleSet: {
      defaultAction: 'Deny'
      ipRules: [
        for range in allowedIpRanges: {
          action: 'Allow'
          value: range
        }
      ]
    }
    policies: {
      // ACR can disable artifact export only while public network access is disabled.
      exportPolicy: {
        status: empty(allowedIpRanges) ? 'disabled' : 'enabled'
      }
      retentionPolicy: {
        status: 'enabled'
        days: 30
      }
    }
  }
}

resource kubeletPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(registry.id, kubeletPrincipalId, acrPullRoleId)
  scope: registry
  properties: {
    principalId: kubeletPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', acrPullRoleId)
  }
}

module registryEndpoint 'private-endpoint.bicep' = {
  name: '${name}-registry-pe'
  params: {
    name: '${name}-registry-pe'
    location: location
    subnetId: privateEndpointSubnetId
    targetResourceId: registry.id
    groupId: 'registry'
    privateDnsZoneIds: [
      acrPrivateDnsZoneId
    ]
    tags: tags
  }
}

output name string = registry.name
output loginServer string = registry.properties.loginServer
