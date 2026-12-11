@description('Azure region for the virtual network and security groups.')
param location string

@description('Lowercase prefix used for resource names.')
param namePrefix string

param vnetAddressPrefix string
param aksSubnetPrefix string
param privateEndpointSubnetPrefix string
param apimSubnetPrefix string

@description('Private HTTPS hostname of the AKS serving gateway. The first label becomes the A record.')
param privateServingHostname string

@description('Static internal load balancer IP in the AKS subnet.')
param privateServingIp string

@description('Principal ID of the AKS control-plane identity, which manages internal load balancers in the AKS subnet.')
param aksControlPlanePrincipalId string

param tags object

var networkContributorRoleId = '4d97b98b-1d4f-4787-a291-c67834d212e7'
var servingLabels = split(privateServingHostname, '.')
var servingZoneName = join(skip(servingLabels, 1), '.')

func ipToInt(value string) int => reduce(map(split(value, '.'), octet => int(octet)), 0, (acc, octet) => acc * 256 + octet)

// Azure reserves the first four addresses and the last address of every subnet.
var aksRange = parseCidr(aksSubnetPrefix)
var servingIpIsUsable = length(split(privateServingIp, '.')) == 4 && ipToInt(privateServingIp) >= ipToInt(aksRange.firstUsable) + 3 && ipToInt(privateServingIp) <= ipToInt(aksRange.lastUsable)
var validatedServingIp = servingIpIsUsable
  ? privateServingIp
  : fail('privateServingIp must be a usable address inside aksSubnetPrefix.')
var privateDnsZoneNames = {
  blob: 'privatelink.blob.${environment().suffixes.storage}'
  acr: 'privatelink.azurecr.io'
  vault: 'privatelink.vaultcore.azure.net'
  openai: 'privatelink.openai.azure.com'
  cognitiveServices: 'privatelink.cognitiveservices.azure.com'
  aiServices: 'privatelink.services.ai.azure.com'
}

// The serving gateway's internal load balancer keeps floating IP, so packets reach the nodes addressed to the
// frontend IP. Only the APIM subnet may call it; other VNet sources (peered networks included) are denied.
resource aksNsg 'Microsoft.Network/networkSecurityGroups@2024-07-01' = {
  name: '${namePrefix}-aks-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'AllowApimToPrivateServing'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: apimSubnetPrefix
          sourcePortRange: '*'
          destinationAddressPrefix: validatedServingIp
          destinationPortRange: '443'
        }
      }
      {
        name: 'DenyVnetToPrivateServing'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Deny'
          protocol: '*'
          sourceAddressPrefix: 'VirtualNetwork'
          sourcePortRange: '*'
          destinationAddressPrefix: validatedServingIp
          destinationPortRange: '*'
        }
      }
    ]
  }
}

resource privateEndpointNsg 'Microsoft.Network/networkSecurityGroups@2024-07-01' = {
  name: '${namePrefix}-pe-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: []
  }
}

resource apimNsg 'Microsoft.Network/networkSecurityGroups@2024-07-01' = {
  name: '${namePrefix}-apim-nsg'
  location: location
  tags: tags
  properties: {
    securityRules: [
      {
        name: 'AllowKeyVaultOutbound'
        properties: {
          description: 'API Management v2 dependency on Azure Key Vault.'
          priority: 100
          direction: 'Outbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: 'VirtualNetwork'
          sourcePortRange: '*'
          destinationAddressPrefix: 'AzureKeyVault'
          destinationPortRange: '443'
        }
      }
    ]
  }
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-07-01' = {
  name: '${namePrefix}-vnet'
  location: location
  tags: tags
  properties: {
    addressSpace: {
      addressPrefixes: [
        vnetAddressPrefix
      ]
    }
    subnets: [
      {
        name: 'aks'
        properties: {
          addressPrefix: aksSubnetPrefix
          networkSecurityGroup: {
            id: aksNsg.id
          }
        }
      }
      {
        name: 'private-endpoints'
        properties: {
          addressPrefix: privateEndpointSubnetPrefix
          privateEndpointNetworkPolicies: 'Enabled'
          networkSecurityGroup: {
            id: privateEndpointNsg.id
          }
        }
      }
      {
        name: 'apim'
        properties: {
          addressPrefix: apimSubnetPrefix
          networkSecurityGroup: {
            id: apimNsg.id
          }
          delegations: [
            {
              name: 'apim-v2-integration'
              properties: {
                serviceName: 'Microsoft.Web/serverFarms'
              }
            }
          ]
        }
      }
    ]
  }
}

resource aksSubnet 'Microsoft.Network/virtualNetworks/subnets@2024-07-01' existing = {
  parent: vnet
  name: 'aks'
}

resource aksSubnetNetworkContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(aksSubnet.id, aksControlPlanePrincipalId, networkContributorRoleId)
  scope: aksSubnet
  properties: {
    principalId: aksControlPlanePrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', networkContributorRoleId)
  }
}

resource zones 'Microsoft.Network/privateDnsZones@2024-06-01' = [for zone in items(privateDnsZoneNames): {
  name: zone.value
  location: 'global'
  tags: tags
}]

resource zoneLinks 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = [for (zone, i) in items(privateDnsZoneNames): {
  parent: zones[i]
  name: '${namePrefix}-vnet-link'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}]

// Deployed on its own: an existing reference to a zone from the loop above fails ARM validation as a duplicate.
resource servingZone 'Microsoft.Network/privateDnsZones@2024-06-01' = {
  name: servingZoneName
  location: 'global'
  tags: tags
}

resource servingZoneLink 'Microsoft.Network/privateDnsZones/virtualNetworkLinks@2024-06-01' = {
  parent: servingZone
  name: '${namePrefix}-vnet-link'
  location: 'global'
  tags: tags
  properties: {
    registrationEnabled: false
    virtualNetwork: {
      id: vnet.id
    }
  }
}

resource servingRecord 'Microsoft.Network/privateDnsZones/A@2024-06-01' = {
  parent: servingZone
  name: first(servingLabels)
  properties: {
    ttl: 300
    aRecords: [
      {
        ipv4Address: validatedServingIp
      }
    ]
  }
}

output vnetId string = vnet.id
output aksSubnetId string = aksSubnet.id
output privateEndpointSubnetId string = resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, 'private-endpoints')
output apimSubnetId string = resourceId('Microsoft.Network/virtualNetworks/subnets', vnet.name, 'apim')
output privateDnsZoneIds object = {
  blob: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.blob)
  acr: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.acr)
  vault: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.vault)
  openai: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.openai)
  cognitiveServices: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.cognitiveServices)
  aiServices: resourceId('Microsoft.Network/privateDnsZones', privateDnsZoneNames.aiServices)
}
