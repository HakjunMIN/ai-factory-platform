// Admits operator ranges to Storage and Key Vault for a validation run from a host outside the VNet.
// The resources set publicNetworkAccess to SecuredByPerimeter, so only these rules govern public inbound traffic;
// private endpoint traffic is not affected.
param location string
param name string

@description('Public IPv4 CIDRs admitted inbound.')
param allowedIpRanges array

@description('Resource IDs of the Storage account and Key Vault the perimeter governs.')
param resourceIds array

param tags object

resource perimeter 'Microsoft.Network/networkSecurityPerimeters@2024-07-01' = {
  name: name
  location: location
  tags: tags
  properties: {}
}

resource profile 'Microsoft.Network/networkSecurityPerimeters/profiles@2024-07-01' = {
  parent: perimeter
  name: 'operator'
  properties: {}
}

resource operatorInbound 'Microsoft.Network/networkSecurityPerimeters/profiles/accessRules@2024-07-01' = {
  parent: profile
  name: 'operator-inbound'
  properties: {
    direction: 'Inbound'
    addressPrefixes: allowedIpRanges
  }
}

// Enforced ignores the resource firewall and trusted-service bypass; Learning would fall back to them.
resource associations 'Microsoft.Network/networkSecurityPerimeters/resourceAssociations@2024-07-01' = [
  for resourceId in resourceIds: {
    parent: perimeter
    name: last(split(resourceId, '/'))
    properties: {
      privateLinkResource: {
        id: resourceId
      }
      profile: {
        id: profile.id
      }
      accessMode: 'Enforced'
    }
    dependsOn: [
      operatorInbound
    ]
  }
]

output name string = perimeter.name
