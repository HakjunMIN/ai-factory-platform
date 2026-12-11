param oidcIssuerUrl string
param trainingIdentityName string
param servingIdentityName string
param tlsIdentityName string

var audiences = [
  'api://AzureADTokenExchange'
]

resource training 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: trainingIdentityName
}

resource serving 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: servingIdentityName
}

resource tls 'Microsoft.ManagedIdentity/userAssignedIdentities@2024-11-30' existing = {
  name: tlsIdentityName
}

// Subjects must match platform/policies/workload-service-accounts.yaml.
resource trainingCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2024-11-30' = {
  parent: training
  name: 'aks-model-training-train-workload'
  properties: {
    issuer: oidcIssuerUrl
    subject: 'system:serviceaccount:model-training:train-workload'
    audiences: audiences
  }
}

resource servingCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2024-11-30' = {
  parent: serving
  name: 'aks-model-serving-serve-workload'
  properties: {
    issuer: oidcIssuerUrl
    subject: 'system:serviceaccount:model-serving:serve-workload'
    audiences: audiences
  }
}

resource tlsCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2024-11-30' = {
  parent: tls
  name: 'aks-platform-gateway-gateway-tls'
  properties: {
    issuer: oidcIssuerUrl
    subject: 'system:serviceaccount:platform-gateway:gateway-tls'
    audiences: audiences
  }
}
