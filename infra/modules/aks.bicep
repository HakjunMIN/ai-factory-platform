param location string
param name string
param tags object
param tenantId string

@description('Empty selects the AKS default version. ValidatingAdmissionPolicy requires 1.30 or later.')
param kubernetesVersion string

param controlPlaneIdentityId string

@description('Pre-created kubelet identity: {id, clientId, principalId}.')
param kubelet object

param subnetId string
param podCidr string
param serviceCidr string
param dnsServiceIp string

param adminGroupObjectId string
param modelDeveloperGroupObjectId string

param availabilityZones array
param gpuAvailabilityZones array

param systemVmSize string
param cpuVmSize string
param cpuMaxCount int

@description('Free has no uptime SLA; use it only for short validation runs.')
@allowed([
  'Free'
  'Standard'
])
param tier string

@minValue(1)
@maxValue(3)
param systemMinCount int

@description('Empty keeps the private API server. Otherwise the API server is public and limited to these CIDRs.')
param authorizedIpRanges array

param enableGpu bool

@description('Spot pools cost less but can be evicted at any time. Priority is immutable per pool.')
@allowed([
  'Regular'
  'Spot'
])
param gpuPriority string

param trainVmSize string
param trainMaxCount int
param serveVmSize string

@minValue(0)
param serveMinCount int
param serveMaxCount int

param logAnalyticsWorkspaceId string
param prometheusRuleId string
param containerInsightsRuleId string

var clusterUserRoleId = '4abbcc35-e782-43d8-92c5-2d3f1bd2253f'

// AKS installs and upgrades the NVIDIA driver, device plugin and DCGM exporter. Both settings are immutable per pool.
var managedGpu = {
  driver: 'Install'
  nvidia: {
    managementMode: 'Managed'
  }
}

// Regular GPU pools replace nodes one at a time instead of surging, so upgrades never need extra GPU quota.
// Spot pools have no surge nodes and AKS rejects maxUnavailable on them, so they keep the service default.
var gpuUpgrade = {
  maxSurge: '0'
  maxUnavailable: '1'
}

var privateApiServer = {
  enablePrivateCluster: true
  enablePrivateClusterPublicFQDN: false
  privateDNSZone: 'system'
}

// Authorized IP ranges can't be combined with a private cluster.
var operatorApiServer = {
  enablePrivateCluster: false
  authorizedIPRanges: authorizedIpRanges
}

resource cluster 'Microsoft.ContainerService/managedClusters@2026-08-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: 'Base'
    tier: tier
  }
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${controlPlaneIdentityId}': {}
    }
  }
  properties: {
    kubernetesVersion: empty(kubernetesVersion) ? null : kubernetesVersion
    dnsPrefix: name
    enableRBAC: true
    disableLocalAccounts: true
    aadProfile: {
      managed: true
      enableAzureRBAC: true
      adminGroupObjectIDs: [
        adminGroupObjectId
      ]
      tenantID: tenantId
    }
    apiServerAccessProfile: empty(authorizedIpRanges) ? privateApiServer : operatorApiServer
    identityProfile: {
      kubeletidentity: {
        resourceId: kubelet.id
        clientId: kubelet.clientId
        objectId: kubelet.principalId
      }
    }
    oidcIssuerProfile: {
      enabled: true
    }
    securityProfile: {
      workloadIdentity: {
        enabled: true
      }
    }
    autoUpgradeProfile: {
      upgradeChannel: 'patch'
      nodeOSUpgradeChannel: 'NodeImage'
    }
    networkProfile: {
      networkPlugin: 'azure'
      networkPluginMode: 'overlay'
      networkDataplane: 'cilium'
      networkPolicy: 'cilium'
      podCidr: podCidr
      serviceCidr: serviceCidr
      dnsServiceIP: dnsServiceIp
      loadBalancerSku: 'standard'
      outboundType: 'loadBalancer'
    }
    // Container Insights through azureMonitorProfile, as in the current AKS templates; no legacy omsagent add-on.
    azureMonitorProfile: {
      metrics: {
        enabled: true
        kubeStateMetrics: {
          metricLabelsAllowlist: ''
          metricAnnotationsAllowList: ''
        }
      }
      containerInsights: {
        enabled: true
        logAnalyticsWorkspaceResourceId: logAnalyticsWorkspaceId
      }
    }
    addonProfiles: {
      azureKeyvaultSecretsProvider: {
        enabled: true
        config: {
          enableSecretRotation: 'true'
        }
      }
      azurepolicy: {
        enabled: true
      }
    }
    ingressProfile: {
      gatewayAPI: {
        installation: 'Standard'
      }
      webAppRouting: {
        enabled: true
        // Without this the add-on also creates a default NGINX ingress controller behind a public load balancer.
        nginx: {
          defaultIngressControllerType: 'None'
        }
        gatewayAPIImplementations: {
          appRoutingIstio: {
            mode: 'Enabled'
          }
        }
      }
    }
    agentPoolProfiles: [
      {
        name: 'systempool'
        mode: 'System'
        osType: 'Linux'
        osSKU: 'AzureLinux'
        vmSize: systemVmSize
        type: 'VirtualMachineScaleSets'
        count: systemMinCount
        enableAutoScaling: true
        minCount: systemMinCount
        maxCount: 3
        maxPods: 110
        nodeTaints: [
          'CriticalAddonsOnly=true:NoSchedule'
        ]
        vnetSubnetID: subnetId
        availabilityZones: availabilityZones
        upgradeSettings: {
          maxSurge: '33%'
        }
      }
    ]
  }
}

// Pools are chained because AKS rejects concurrent agent pool operations on one cluster.
resource cpuPool 'Microsoft.ContainerService/managedClusters/agentPools@2026-08-01' = {
  parent: cluster
  name: 'cpupool'
  properties: {
    mode: 'User'
    osType: 'Linux'
    osSKU: 'AzureLinux'
    vmSize: cpuVmSize
    type: 'VirtualMachineScaleSets'
    count: 1
    enableAutoScaling: true
    minCount: 1
    maxCount: cpuMaxCount
    maxPods: 110
    nodeLabels: {
      workload: 'cpu'
    }
    vnetSubnetID: subnetId
    availabilityZones: availabilityZones
    upgradeSettings: {
      maxSurge: '33%'
    }
  }
}

resource trainPool 'Microsoft.ContainerService/managedClusters/agentPools@2026-08-01' = if (enableGpu) {
  parent: cluster
  name: 'trainpool'
  dependsOn: [
    cpuPool
  ]
  properties: {
    mode: 'User'
    osType: 'Linux'
    osSKU: 'Ubuntu'
    vmSize: trainVmSize
    type: 'VirtualMachineScaleSets'
    // Evicted Spot nodes are deleted so they never hold quota; -1 caps the price at the regular rate.
    scaleSetPriority: gpuPriority
    scaleSetEvictionPolicy: gpuPriority == 'Spot' ? 'Delete' : null
    spotMaxPrice: gpuPriority == 'Spot' ? -1 : null
    count: 0
    enableAutoScaling: true
    minCount: 0
    maxCount: trainMaxCount
    maxPods: 110
    osDiskSizeGB: 256
    nodeLabels: {
      workload: 'training'
    }
    nodeTaints: [
      'workload=training:NoSchedule'
    ]
    gpuProfile: managedGpu
    vnetSubnetID: subnetId
    availabilityZones: gpuAvailabilityZones
    upgradeSettings: gpuPriority == 'Spot' ? null : gpuUpgrade
  }
}

resource servePool 'Microsoft.ContainerService/managedClusters/agentPools@2026-08-01' = if (enableGpu) {
  parent: cluster
  name: 'servepool'
  dependsOn: [
    trainPool
  ]
  properties: {
    mode: 'User'
    osType: 'Linux'
    osSKU: 'Ubuntu'
    vmSize: serveVmSize
    type: 'VirtualMachineScaleSets'
    scaleSetPriority: gpuPriority
    scaleSetEvictionPolicy: gpuPriority == 'Spot' ? 'Delete' : null
    spotMaxPrice: gpuPriority == 'Spot' ? -1 : null
    count: serveMinCount
    enableAutoScaling: true
    minCount: serveMinCount
    maxCount: serveMaxCount
    maxPods: 110
    osDiskSizeGB: 256
    nodeLabels: {
      workload: 'serving'
    }
    nodeTaints: [
      'workload=serving:NoSchedule'
    ]
    gpuProfile: managedGpu
    vnetSubnetID: subnetId
    availabilityZones: gpuAvailabilityZones
    upgradeSettings: gpuPriority == 'Spot' ? null : gpuUpgrade
  }
}

// AKS managed KubeRay and Kueue (preview, AKS 1.34+). Extension operations wait for the pools
// because AKS rejects concurrent cluster operations, and managed Kueue builds flavors from user nodes.
// Every pool is listed because ARM drops dependencies on skipped conditional pools.
resource kuberay 'Microsoft.KubernetesConfiguration/extensions@2024-11-01' = {
  scope: cluster
  name: 'kuberay'
  dependsOn: [
    cpuPool
    trainPool
    servePool
  ]
  properties: {
    extensionType: 'microsoft.kuberay'
    releaseTrain: 'preview'
    autoUpgradeMinorVersion: true
    scope: {
      cluster: {
        releaseNamespace: 'kuberay-system'
      }
    }
  }
}

resource kueue 'Microsoft.KubernetesConfiguration/extensions@2024-11-01' = {
  scope: cluster
  name: 'aks-kueue'
  dependsOn: [
    cpuPool
    trainPool
    servePool
    kuberay
  ]
  properties: {
    extensionType: 'microsoft.kueue'
    releaseTrain: 'preview'
    autoUpgradeMinorVersion: true
    // The extension requires this namespace.
    scope: {
      cluster: {
        releaseNamespace: 'kueue-system'
      }
    }
  }
}

// The agents find their rules through these association names.
resource containerInsightsAssociation 'Microsoft.Insights/dataCollectionRuleAssociations@2023-03-11' = {
  name: 'ContainerInsightsExtension'
  scope: cluster
  properties: {
    description: 'Container Insights logs and events. Deleting this association stops container log collection.'
    dataCollectionRuleId: containerInsightsRuleId
  }
}

resource prometheusAssociation 'Microsoft.Insights/dataCollectionRuleAssociations@2023-03-11' = {
  name: 'MSProm-${location}-${name}'
  scope: cluster
  properties: {
    description: 'Managed Prometheus. Deleting this association stops metric collection.'
    dataCollectionRuleId: prometheusRuleId
  }
}

resource auditLogs 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'kube-audit-admin'
  scope: cluster
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logAnalyticsDestinationType: 'Dedicated'
    logs: [
      {
        category: 'kube-audit-admin'
        enabled: true
      }
    ]
  }
}

// Cluster User lets each group fetch a kubeconfig; Kubernetes RBAC in platform/policies scopes what it can do.
resource clusterUsers 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for groupId in [adminGroupObjectId, modelDeveloperGroupObjectId]: {
    name: guid(cluster.id, groupId, clusterUserRoleId)
    scope: cluster
    properties: {
      principalId: groupId
      principalType: 'Group'
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', clusterUserRoleId)
    }
  }
]

output name string = cluster.name
output id string = cluster.id
output oidcIssuerUrl string = cluster.properties.oidcIssuerProfile.issuerURL
