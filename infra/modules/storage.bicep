param location string
param name string

@allowed([
  'Standard_LRS'
  'Standard_ZRS'
  'Standard_GRS'
  'Standard_GZRS'
])
param skuName string

param privateEndpointSubnetId string
param blobPrivateDnsZoneId string
param trainingPrincipalId string
param servingPrincipalId string

@description('Empty keeps public network access disabled. Otherwise only these CIDRs reach the public endpoint.')
param allowedIpRanges array

param tags object

var blobDataContributorRoleId = 'ba92f5b4-2d11-453d-a403-e96b0029c9fe'
var blobDataReaderRoleId = '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'

resource storage 'Microsoft.Storage/storageAccounts@2025-01-01' = {
  name: name
  location: location
  tags: tags
  kind: 'StorageV2'
  sku: {
    name: skuName
  }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowCrossTenantReplication: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    isHnsEnabled: false
    isLocalUserEnabled: false
    isSftpEnabled: false
    minimumTlsVersion: 'TLS1_2'
    publicNetworkAccess: empty(allowedIpRanges) ? 'Disabled' : 'Enabled'
    supportsHttpsTrafficOnly: true
    sasPolicy: {
      expirationAction: 'Log'
      sasExpirationPeriod: '0.01:00:00'
    }
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
      // Storage IP rules reject /31 and /32 prefixes, so a single address is passed without its prefix.
      ipRules: [
        for range in allowedIpRanges: {
          action: 'Allow'
          value: endsWith(range, '/32') ? substring(range, 0, length(range) - 3) : range
        }
      ]
      virtualNetworkRules: []
    }
    encryption: {
      keySource: 'Microsoft.Storage'
      requireInfrastructureEncryption: true
      services: {
        blob: {
          enabled: true
          keyType: 'Account'
        }
      }
    }
  }
}

resource blobService 'Microsoft.Storage/storageAccounts/blobServices@2025-01-01' = {
  parent: storage
  name: 'default'
  properties: {
    isVersioningEnabled: true
    deleteRetentionPolicy: {
      enabled: true
      days: 14
    }
    containerDeleteRetentionPolicy: {
      enabled: true
      days: 14
    }
  }
}

resource datasets 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: 'datasets'
  properties: {
    publicAccess: 'None'
  }
}

resource artifacts 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: 'artifacts'
  properties: {
    publicAccess: 'None'
  }
}

resource models 'Microsoft.Storage/storageAccounts/blobServices/containers@2025-01-01' = {
  parent: blobService
  name: 'models'
  properties: {
    publicAccess: 'None'
  }
}

// Training, evaluation and export jobs write datasets, adapters and merged models.
resource trainingDatasets 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(datasets.id, trainingPrincipalId, blobDataContributorRoleId)
  scope: datasets
  properties: {
    principalId: trainingPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataContributorRoleId)
  }
}

resource trainingArtifacts 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(artifacts.id, trainingPrincipalId, blobDataContributorRoleId)
  scope: artifacts
  properties: {
    principalId: trainingPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataContributorRoleId)
  }
}

resource trainingModels 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(models.id, trainingPrincipalId, blobDataContributorRoleId)
  scope: models
  properties: {
    principalId: trainingPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataContributorRoleId)
  }
}

// Serving can only read exported models.
resource servingModels 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(models.id, servingPrincipalId, blobDataReaderRoleId)
  scope: models
  properties: {
    principalId: servingPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', blobDataReaderRoleId)
  }
}

module blobEndpoint 'private-endpoint.bicep' = {
  name: '${name}-blob-pe'
  params: {
    name: '${name}-blob-pe'
    location: location
    subnetId: privateEndpointSubnetId
    targetResourceId: storage.id
    groupId: 'blob'
    privateDnsZoneIds: [
      blobPrivateDnsZoneId
    ]
    tags: tags
  }
}

output name string = storage.name
output id string = storage.id
