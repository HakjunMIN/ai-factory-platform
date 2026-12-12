targetScope = 'resourceGroup'

@description('Azure region. Verify APIM Standard v2, GPU quota and Foundry model availability before deployment.')
param location string

@description('Lowercase letters and digits only, starting with a letter.')
@minLength(3)
@maxLength(8)
param namePrefix string

param tags object = {}

@description('VNet address space. Must not overlap networks that will be peered or connected later.')
param vnetAddressPrefix string
param aksSubnetPrefix string
param privateEndpointSubnetPrefix string

@description('Dedicated APIM Standard v2 integration subnet, /27 or larger.')
param apimSubnetPrefix string

@description('Private HTTPS hostname for the AKS serving gateway, for example llm.serving.contoso.internal.')
param privateServingHostname string

@description('Unused static IP in aksSubnetPrefix for the internal serving load balancer.')
param privateServingIp string

param tenantId string = tenant().tenantId

param apimPublisherEmail string
param apimPublisherName string

@minValue(1)
param apimCapacity int = 1

@allowed([
  'Standard_LRS'
  'Standard_ZRS'
  'Standard_GRS'
  'Standard_GZRS'
])
param storageSkuName string = 'Standard_ZRS'

@minValue(30)
@maxValue(730)
param logRetentionInDays int = 30

@description('Daily Log Analytics ingestion cap in GB; -1 means no cap.')
param logDailyQuotaGb int = -1

@description('Creates the training and serving GPU node pools. Incurs GPU cost when enabled.')
param enableGpu bool = false

@description('Regular or Spot GPU nodes. Spot is cheaper but evictable and uses the low-priority vCPU quota. Immutable per pool.')
@allowed([
  'Regular'
  'Spot'
])
param gpuPriority string = 'Regular'

@description('Operator public IPv4 CIDRs for a run without a VNet-connected host. Empty keeps the AKS API server, ACR, Storage and Key Vault private. Otherwise the AKS API server and ACR become public but limited to these ranges, and a network security perimeter admits only these ranges to Storage and Key Vault; Foundry and model serving stay private.')
param operatorIpRanges array = []

@description('AKS control plane tier. Free has no uptime SLA; use it only for short validation runs.')
@allowed([
  'Free'
  'Standard'
])
param aksTier string = 'Standard'

@description('Minimum system nodes. One node saves cost in a validation run but has no redundancy.')
@minValue(1)
@maxValue(3)
param systemMinCount int = 2

@description('Entra group that receives AKS cluster-admin. Run the bootstrap as a member of this group.')
param aksAdminGroupObjectId string

@description('Entra group for model developers. Kubernetes RBAC limits it to RayJob and RayService work.')
param modelDeveloperGroupObjectId string

@description('Empty selects the AKS default version. Must be 1.34 or later for the managed KubeRay and Kueue extensions.')
param kubernetesVersion string = ''

@description('Overlay pod CIDR. Must not overlap the VNet or serviceCidr.')
param podCidr string = '10.244.0.0/16'

@description('Kubernetes service CIDR. Must not overlap the VNet or podCidr.')
param serviceCidr string = '10.0.0.0/16'
param dnsServiceIp string = '10.0.0.10'

@description('Zones for the system and CPU pools. Empty means regional placement.')
param availabilityZones array = []

@description('Zones for GPU pools. Empty avoids zonal GPU capacity mismatches.')
param gpuAvailabilityZones array = []

param systemVmSize string = 'Standard_D4ds_v5'
param cpuVmSize string = 'Standard_D8ds_v5'

@minValue(1)
param cpuMaxCount int = 3

@description('Training GPU SKU. The Kueue GPU quota and ResourceQuota assume one GPU per node.')
param trainVmSize string = 'Standard_NC24ads_A100_v4'

@description('Maximum training nodes. Keep equal to the Kueue training-gpu nvidia.com/gpu quota.')
@minValue(1)
param trainMaxCount int = 4

@description('Serving GPU SKU. The serving ResourceQuota assumes one GPU per node.')
param serveVmSize string = 'Standard_NC24ads_A100_v4'

@description('Minimum serving nodes. 0 lets the pool scale in when no model is served, with a cold start on the next deployment.')
@minValue(0)
param serveMinCount int = 1

@description('Maximum serving nodes. Keep equal to the model-serving nvidia.com/gpu ResourceQuota.')
@minValue(1)
param serveMaxCount int = 2

@description('Creates a Foundry model deployment. Requires verified model, version, SKU and quota.')
param deployFoundryModel bool = false

param foundryDeploymentName string = ''
param foundryModelFormat string = 'OpenAI'
param foundryModelName string = ''
param foundryModelVersion string = ''
param foundryDeploymentSkuName string = ''
param foundryDeploymentCapacity int = 0

@description('Issuer thumbprint (SHA-1, SHA-256 or SHA-512) of the private CA that issued the serving certificate. Empty trusts only public CAs.')
param privateServingCaThumbprint string = ''

@description('Model API calls per minute for each caller and model alias. Standard v2 enforces it approximately.')
@minValue(1)
param modelApiCallsPerMinute int = 60

@description('Publishes the model product in the developer portal. Set true after the first model alias is published.')
param modelApiProductPublished bool = false

@description('OAuth 2.0 authorization server created in the portal for the developer portal test console. Empty disables it.')
param testConsoleAuthorizationServer string = ''

@description('Email addresses for platform alerts. Empty still records fired alerts in Azure Monitor.')
param alertEmailReceivers array = []

@description('Model API 5xx responses per 5 minutes. Initial alert level, not an SLO; tune after measurement.')
@minValue(1)
param alertServerErrorsPer5Minutes int = 10

@description('Average model backend duration in ms over 15 minutes, including full streaming time. Initial alert level, not an SLO.')
@minValue(1)
param alertBackendDurationMs int = 60000

@description('Model API 429 responses per 5 minutes. Initial alert level, not an SLO; tune after measurement.')
@minValue(1)
param alertThrottledPer5Minutes int = 50

@description('vLLM requests waiting per model for 10 minutes. Initial alert level, not an SLO; tune after measurement.')
@minValue(1)
param alertServingWaitingRequests int = 10

@description('Minutes a Kueue ClusterQueue may hold pending workloads before alerting. Initial alert level, not an SLO.')
@minValue(1)
param alertTrainingQueueMinutes int = 60

var suffix = uniqueString(subscription().id, resourceGroup().id, namePrefix)
var names = {
  storage: take('${namePrefix}st${suffix}', 24)
  acr: take('${namePrefix}acr${suffix}', 50)
  keyVault: take('${namePrefix}-kv-${suffix}', 24)
  perimeter: '${namePrefix}-nsp-${suffix}'
  foundry: '${namePrefix}-ai-${suffix}'
  apim: '${namePrefix}-apim-${suffix}'
  aks: '${namePrefix}-aks-${suffix}'
}

module identity 'modules/identity.bicep' = {
  name: 'identity'
  params: {
    location: location
    namePrefix: namePrefix
    tags: tags
  }
}

module network 'modules/network.bicep' = {
  name: 'network'
  params: {
    location: location
    namePrefix: namePrefix
    vnetAddressPrefix: vnetAddressPrefix
    aksSubnetPrefix: aksSubnetPrefix
    privateEndpointSubnetPrefix: privateEndpointSubnetPrefix
    apimSubnetPrefix: apimSubnetPrefix
    privateServingHostname: privateServingHostname
    privateServingIp: privateServingIp
    aksControlPlanePrincipalId: identity.outputs.aksControlPlane.principalId
    tags: tags
  }
}

module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    namePrefix: namePrefix
    retentionInDays: logRetentionInDays
    dailyQuotaGb: logDailyQuotaGb
    clusterName: names.aks
    tags: tags
  }
}

module storage 'modules/storage.bicep' = {
  name: 'storage'
  params: {
    location: location
    name: names.storage
    skuName: storageSkuName
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    blobPrivateDnsZoneId: network.outputs.privateDnsZoneIds.blob
    trainingPrincipalId: identity.outputs.training.principalId
    servingPrincipalId: identity.outputs.serving.principalId
    allowedIpRanges: operatorIpRanges
    tags: tags
  }
}

module acr 'modules/acr.bicep' = {
  name: 'acr'
  params: {
    location: location
    name: names.acr
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    acrPrivateDnsZoneId: network.outputs.privateDnsZoneIds.acr
    kubeletPrincipalId: identity.outputs.kubelet.principalId
    allowedIpRanges: operatorIpRanges
    tags: tags
  }
}

module keyVault 'modules/keyvault.bicep' = {
  name: 'keyvault'
  params: {
    location: location
    name: names.keyVault
    tenantId: tenantId
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    vaultPrivateDnsZoneId: network.outputs.privateDnsZoneIds.vault
    tlsPrincipalId: identity.outputs.tls.principalId
    allowedIpRanges: operatorIpRanges
    tags: tags
  }
}

module perimeter 'modules/perimeter.bicep' = if (!empty(operatorIpRanges)) {
  name: 'perimeter'
  params: {
    location: location
    name: names.perimeter
    allowedIpRanges: operatorIpRanges
    resourceIds: [
      storage.outputs.id
      keyVault.outputs.id
    ]
    tags: tags
  }
}

module foundry 'modules/foundry.bicep' = {
  name: 'foundry'
  params: {
    location: location
    name: names.foundry
    privateEndpointSubnetId: network.outputs.privateEndpointSubnetId
    privateDnsZoneIds: [
      network.outputs.privateDnsZoneIds.openai
      network.outputs.privateDnsZoneIds.cognitiveServices
      network.outputs.privateDnsZoneIds.aiServices
    ]
    deployModel: deployFoundryModel
    deploymentName: foundryDeploymentName
    modelFormat: foundryModelFormat
    modelName: foundryModelName
    modelVersion: foundryModelVersion
    deploymentSkuName: foundryDeploymentSkuName
    deploymentCapacity: foundryDeploymentCapacity
    tags: tags
  }
}

module apim 'modules/apim.bicep' = {
  name: 'apim'
  params: {
    location: location
    name: names.apim
    publisherEmail: apimPublisherEmail
    publisherName: apimPublisherName
    capacity: apimCapacity
    apimSubnetId: network.outputs.apimSubnetId
    appInsightsName: monitoring.outputs.appInsightsName
    foundryAccountName: foundry.outputs.name
    foundryModelFormat: foundryModelFormat
    privateServingHostname: privateServingHostname
    privateServingCaThumbprint: privateServingCaThumbprint
    modelApiCallsPerMinute: modelApiCallsPerMinute
    modelApiProductPublished: modelApiProductPublished
    testConsoleAuthorizationServer: testConsoleAuthorizationServer
    tags: tags
  }
}

module aks 'modules/aks.bicep' = {
  name: 'aks'
  params: {
    location: location
    name: names.aks
    tags: tags
    tenantId: tenantId
    kubernetesVersion: kubernetesVersion
    controlPlaneIdentityId: identity.outputs.aksControlPlane.id
    kubelet: identity.outputs.kubelet
    subnetId: network.outputs.aksSubnetId
    podCidr: podCidr
    serviceCidr: serviceCidr
    dnsServiceIp: dnsServiceIp
    adminGroupObjectId: aksAdminGroupObjectId
    modelDeveloperGroupObjectId: modelDeveloperGroupObjectId
    availabilityZones: availabilityZones
    gpuAvailabilityZones: gpuAvailabilityZones
    systemVmSize: systemVmSize
    cpuVmSize: cpuVmSize
    cpuMaxCount: cpuMaxCount
    tier: aksTier
    systemMinCount: systemMinCount
    authorizedIpRanges: operatorIpRanges
    enableGpu: enableGpu
    gpuPriority: gpuPriority
    trainVmSize: trainVmSize
    trainMaxCount: trainMaxCount
    serveVmSize: serveVmSize
    serveMinCount: serveMinCount
    serveMaxCount: serveMaxCount
    logAnalyticsWorkspaceId: monitoring.outputs.workspaceId
    prometheusRuleId: monitoring.outputs.prometheusRuleId
    containerInsightsRuleId: monitoring.outputs.containerInsightsRuleId
  }
}

module alerts 'modules/alerts.bicep' = {
  name: 'alerts'
  params: {
    location: location
    namePrefix: namePrefix
    tags: tags
    emailReceivers: alertEmailReceivers
    apimName: apim.outputs.name
    keyVaultName: keyVault.outputs.name
    monitorWorkspaceId: monitoring.outputs.monitorWorkspaceId
    clusterId: aks.outputs.id
    clusterName: aks.outputs.name
    serverErrorsPer5Minutes: alertServerErrorsPer5Minutes
    backendDurationMs: alertBackendDurationMs
    throttledPer5Minutes: alertThrottledPer5Minutes
    servingWaitingRequests: alertServingWaitingRequests
    trainingQueueMinutes: alertTrainingQueueMinutes
  }
}

module federation 'modules/federation.bicep' = {
  name: 'federation'
  params: {
    oidcIssuerUrl: aks.outputs.oidcIssuerUrl
    trainingIdentityName: identity.outputs.training.name
    servingIdentityName: identity.outputs.serving.name
    tlsIdentityName: identity.outputs.tls.name
  }
}

output resourceGroup string = resourceGroup().name
output location string = location
output aksName string = aks.outputs.name
output acrLoginServer string = acr.outputs.loginServer
output storageAccountName string = storage.outputs.name
output trainingIdentityClientId string = identity.outputs.training.clientId
output servingIdentityClientId string = identity.outputs.serving.clientId
output tlsIdentityClientId string = identity.outputs.tls.clientId
output keyVaultName string = keyVault.outputs.name
output apimName string = apim.outputs.name
output apimGatewayUrl string = apim.outputs.gatewayUrl
output apimPortalUrl string = apim.outputs.developerPortalUrl
output foundryEndpoint string = foundry.outputs.openAiV1Endpoint
output foundryDeploymentName string? = foundry.outputs.?deploymentName
output privateServingHostname string = privateServingHostname
output privateServingIp string = privateServingIp
output gpuEnabled bool = enableGpu
output gpuPriority string = gpuPriority
output trainMaxCount int = trainMaxCount
output serveMaxCount int = serveMaxCount
output operatorIpRanges array = operatorIpRanges
