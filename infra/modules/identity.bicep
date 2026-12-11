param location string
param namePrefix string
param tags object

var managedIdentityOperatorRoleId = 'f1a07417-d97a-45cb-824c-7a7467783830'

resource aksControlPlane 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${namePrefix}-aks-id'
  location: location
  tags: tags
}

resource kubelet 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${namePrefix}-kubelet-id'
  location: location
  tags: tags
}

resource training 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${namePrefix}-training-id'
  location: location
  tags: tags
}

resource serving 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${namePrefix}-serving-id'
  location: location
  tags: tags
}

resource tls 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' = {
  name: '${namePrefix}-gateway-tls-id'
  location: location
  tags: tags
}

// AKS can use a pre-created kubelet identity only when its control-plane identity can assign it to nodes.
resource kubeletOperator 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(kubelet.id, aksControlPlane.id, managedIdentityOperatorRoleId)
  scope: kubelet
  properties: {
    principalId: aksControlPlane.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', managedIdentityOperatorRoleId)
  }
}

output aksControlPlane object = {
  id: aksControlPlane.id
  principalId: aksControlPlane.properties.principalId
}
output kubelet object = {
  id: kubelet.id
  clientId: kubelet.properties.clientId
  principalId: kubelet.properties.principalId
}
output training object = {
  name: training.name
  clientId: training.properties.clientId
  principalId: training.properties.principalId
}
output serving object = {
  name: serving.name
  clientId: serving.properties.clientId
  principalId: serving.properties.principalId
}
output tls object = {
  name: tls.name
  clientId: tls.properties.clientId
  principalId: tls.properties.principalId
}
