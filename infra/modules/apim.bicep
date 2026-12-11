param location string
param name string
param publisherEmail string
param publisherName string

@minValue(1)
param capacity int

@description('Delegated Microsoft.Web/serverFarms subnet for Standard v2 outbound VNet integration.')
param apimSubnetId string

param appInsightsName string
param tags object

@description('Existing Foundry account. The APIM identity gets the inference role on it.')
param foundryAccountName string

@description('Foundry model format. OpenAI models need Cognitive Services OpenAI User; other formats need Cognitive Services User.')
param foundryModelFormat string

@description('Private HTTPS hostname of the AKS serving gateway.')
param privateServingHostname string

@description('Issuer thumbprint (SHA-1, SHA-256 or SHA-512) of the private CA that issued the serving certificate. Empty trusts only public CAs.')
param privateServingCaThumbprint string

@minValue(1)
param modelApiCallsPerMinute int

@description('Publishes the model product in the developer portal. Keep false until a model alias is published.')
param modelApiProductPublished bool

@description('Name of a manually created OAuth 2.0 authorization server for the portal test console. Empty leaves the console without OAuth.')
param testConsoleAuthorizationServer string

var monitoringMetricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'
var openAiUserRoleId = '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
var cognitiveServicesUserRoleId = 'a97b65f3-24c7-4388-baec-2e87135dc908'

resource appInsights 'Microsoft.Insights/components@2020-02-02' existing = {
  name: appInsightsName
}

resource foundryAccount 'Microsoft.CognitiveServices/accounts@2025-06-01' existing = {
  name: foundryAccountName
}

// Gateway and developer portal are public by design; backends are reached through VNet integration.
resource apim 'Microsoft.ApiManagement/service@2024-05-01' = {
  name: name
  location: location
  tags: tags
  sku: {
    name: 'StandardV2'
    capacity: capacity
  }
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    publisherEmail: publisherEmail
    publisherName: publisherName
    publicNetworkAccess: 'Enabled'
    virtualNetworkType: 'External'
    virtualNetworkConfiguration: {
      subnetResourceId: apimSubnetId
    }
    developerPortalStatus: 'Enabled'
  }
}

resource telemetryPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, apim.id, monitoringMetricsPublisherRoleId)
  scope: appInsights
  properties: {
    principalId: apim.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisherRoleId)
  }
}

// Application Insights local authentication is disabled, so the logger uses the APIM managed identity.
resource logger 'Microsoft.ApiManagement/service/loggers@2024-05-01' = {
  parent: apim
  name: 'appinsights'
  properties: {
    loggerType: 'applicationInsights'
    resourceId: appInsights.id
    credentials: {
      connectionString: appInsights.properties.ConnectionString
      identityClientId: 'SystemAssigned'
    }
  }
  dependsOn: [
    telemetryPublisher
  ]
}

// Same identity, least privilege per model format; the policy requests tokens for cognitiveservices.azure.com.
resource foundryInvoker 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(foundryAccount.id, apim.id, foundryModelFormat)
  scope: foundryAccount
  properties: {
    principalId: apim.identity.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId(
      'Microsoft.Authorization/roleDefinitions',
      foundryModelFormat == 'OpenAI' ? openAiUserRoleId : cognitiveServicesUserRoleId
    )
  }
}

// No serviceUrl and no policy: until scripts/model_api.py applies the catalog policy, no request reaches a backend.
resource modelApi 'Microsoft.ApiManagement/service/apis@2024-05-01' = {
  parent: apim
  name: 'model-api'
  properties: {
    displayName: 'AI Models'
    description: 'OpenAI-compatible chat API over Foundry and AKS models, selected by model alias.'
    path: 'ai'
    protocols: [
      'https'
    ]
    subscriptionRequired: true
    format: 'openapi'
    value: loadTextContent('../../platform/apim/openapi.yaml')
    // The authorization server holds a client secret, so it is created in the portal; Bicep only references it.
    authenticationSettings: empty(testConsoleAuthorizationServer)
      ? null
      : {
          oAuth2AuthenticationSettings: [
            {
              authorizationServerId: testConsoleAuthorizationServer
            }
          ]
        }
  }
}

resource modelProduct 'Microsoft.ApiManagement/service/products@2024-05-01' = {
  parent: apim
  name: 'ai-models'
  properties: {
    displayName: 'AI Models'
    description: 'Subscription for the model API. An administrator approves each subscription.'
    subscriptionRequired: true
    approvalRequired: true
    state: modelApiProductPublished ? 'published' : 'notPublished'
  }
}

resource modelProductApi 'Microsoft.ApiManagement/service/products/apis@2024-05-01' = {
  parent: modelProduct
  name: modelApi.name
}

// Signed-in portal users only; anonymous visitors (guests) are redirected to sign-in below.
resource modelProductDevelopers 'Microsoft.ApiManagement/service/products/groups@2024-05-01' = {
  parent: modelProduct
  name: 'developers'
}

// v2 tiers reject the legacy portalsettings API; portalconfigs is the replacement. A PUT replaces the whole
// configuration, so every other setting is stated at its service default.
resource portalConfig 'Microsoft.ApiManagement/service/portalconfigs@2024-05-01' = {
  parent: apim
  name: 'default'
  properties: {
    enableBasicAuth: false
    signin: {
      require: true
    }
    signup: {
      termsOfService: {
        requireConsent: false
      }
    }
    delegation: {
      delegateRegistration: false
      delegateSubscription: false
    }
    cors: {
      allowedOrigins: []
    }
    csp: {
      mode: 'disabled'
      allowedSources: []
      reportUri: []
    }
  }
}

resource foundryBackend 'Microsoft.ApiManagement/service/backends@2024-05-01' = {
  parent: apim
  name: 'foundry'
  properties: {
    description: 'Foundry OpenAI-compatible v1 endpoint through its private endpoint.'
    protocol: 'http'
    url: 'https://${foundryAccount.properties.customSubDomainName}.openai.azure.com/openai/v1'
    tls: {
      validateCertificateChain: true
      validateCertificateName: true
    }
  }
}

// v2 tiers trust a private CA only through the backend entity; serverX509Names needs this preview API version.
resource aksBackend 'Microsoft.ApiManagement/service/backends@2025-03-01-preview' = {
  parent: apim
  name: 'aks'
  properties: {
    description: 'AKS serving gateway on the private serving hostname.'
    protocol: 'http'
    url: 'https://${privateServingHostname}/v1'
    tls: union(
      {
        validateCertificateChain: true
        validateCertificateName: true
      },
      empty(privateServingCaThumbprint)
        ? {}
        : {
            serverX509Names: [
              {
                name: privateServingHostname
                issuerCertificateThumbprint: privateServingCaThumbprint
              }
            ]
          }
    )
  }
}

resource callsPerMinute 'Microsoft.ApiManagement/service/namedValues@2024-05-01' = {
  parent: apim
  name: 'model-api-calls-per-minute'
  properties: {
    displayName: 'model-api-calls-per-minute'
    value: string(modelApiCallsPerMinute)
    secret: false
  }
}

// Prompts and completions stay out of telemetry: no headers, no bodies, no LLM message logs.
resource modelApiDiagnostics 'Microsoft.ApiManagement/service/apis/diagnostics@2024-06-01-preview' = {
  parent: modelApi
  name: 'applicationinsights'
  properties: {
    loggerId: logger.id
    alwaysLog: 'allErrors'
    httpCorrelationProtocol: 'W3C'
    verbosity: 'information'
    sampling: {
      samplingType: 'fixed'
      percentage: 100
    }
    frontend: {
      request: {
        headers: []
        body: {
          bytes: 0
        }
      }
      response: {
        headers: []
        body: {
          bytes: 0
        }
      }
    }
    backend: {
      request: {
        headers: []
        body: {
          bytes: 0
        }
      }
      response: {
        headers: []
        body: {
          bytes: 0
        }
      }
    }
    largeLanguageModel: {
      logs: 'disabled'
    }
  }
}

output name string = apim.name
output principalId string = apim.identity.principalId
output gatewayUrl string = apim.properties.gatewayUrl
output developerPortalUrl string = apim.properties.developerPortalUrl
output loggerId string = logger.id
