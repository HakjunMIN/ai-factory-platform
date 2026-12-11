param location string
param name string
param tenantId string
param privateEndpointSubnetId string
param vaultPrivateDnsZoneId string

@description('Principal ID of the gateway TLS identity that syncs the serving certificate.')
param tlsPrincipalId string

@description('Empty keeps public network access disabled. Otherwise a network security perimeter admits only these CIDRs.')
param allowedIpRanges array

param tags object

var secretsUserRoleId = '4633458b-17de-408a-b874-0445c86b69e6'

resource vault 'Microsoft.KeyVault/vaults@2024-11-01' = {
  name: name
  location: location
  tags: tags
  properties: {
    tenantId: tenantId
    sku: {
      family: 'A'
      name: 'standard'
    }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    // Purge protection is irreversible and keeps deleted vault names reserved for the retention period.
    enablePurgeProtection: true
    enabledForDeployment: false
    enabledForDiskEncryption: false
    enabledForTemplateDeployment: false
    // SecuredByPerimeter hands public inbound access to perimeter.bicep, which ignores these ACLs. Policies that
    // rewrite publicNetworkAccess Enabled to Disabled commonly exempt it.
    publicNetworkAccess: empty(allowedIpRanges) ? 'Disabled' : 'SecuredByPerimeter'
    networkAcls: {
      defaultAction: 'Deny'
      bypass: 'None'
      ipRules: []
      virtualNetworkRules: []
    }
  }
}

resource tlsSecretsUser 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(vault.id, tlsPrincipalId, secretsUserRoleId)
  scope: vault
  properties: {
    principalId: tlsPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', secretsUserRoleId)
  }
}

module vaultEndpoint 'private-endpoint.bicep' = {
  name: '${name}-vault-pe'
  params: {
    name: '${name}-vault-pe'
    location: location
    subnetId: privateEndpointSubnetId
    targetResourceId: vault.id
    groupId: 'vault'
    privateDnsZoneIds: [
      vaultPrivateDnsZoneId
    ]
    tags: tags
  }
}

output name string = vault.name
output id string = vault.id
output uri string = vault.properties.vaultUri
