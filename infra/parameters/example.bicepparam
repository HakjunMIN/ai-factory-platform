using '../main.bicep'

// Values without defaults must be supplied through environment variables.
// Do not commit tenant-specific object IDs, email addresses or deployment outputs.
param location = readEnvironmentVariable('AZURE_LOCATION')
param namePrefix = readEnvironmentVariable('PLATFORM_PREFIX', 'aifp')
param tags = {
  workload: 'ai-platform'
  environment: readEnvironmentVariable('PLATFORM_ENVIRONMENT', 'dev')
}

param vnetAddressPrefix = '10.40.0.0/16'
param aksSubnetPrefix = '10.40.0.0/22'
param privateEndpointSubnetPrefix = '10.40.4.0/24'
param apimSubnetPrefix = '10.40.5.0/24'

param privateServingHostname = readEnvironmentVariable('PRIVATE_SERVING_HOSTNAME')
param privateServingIp = '10.40.3.250'

param apimPublisherEmail = readEnvironmentVariable('APIM_PUBLISHER_EMAIL')
param apimPublisherName = readEnvironmentVariable('APIM_PUBLISHER_NAME', 'AI Platform Team')
// Empty trusts only public CAs for the AKS serving certificate; see docs/guides/06-model-api.md.
param privateServingCaThumbprint = readEnvironmentVariable('PRIVATE_SERVING_CA_THUMBPRINT', '')
param modelApiCallsPerMinute = 60
// Developer portal: publish the product after the first alias is published; the authorization server is created
// manually. See docs/guides/07-developer-portal.md.
param modelApiProductPublished = bool(readEnvironmentVariable('MODEL_API_PRODUCT_PUBLISHED', 'false'))
param testConsoleAuthorizationServer = readEnvironmentVariable('TEST_CONSOLE_AUTHORIZATION_SERVER', '')

param aksAdminGroupObjectId = readEnvironmentVariable('AKS_ADMIN_GROUP_OBJECT_ID')
param modelDeveloperGroupObjectId = readEnvironmentVariable('MODEL_DEVELOPER_GROUP_OBJECT_ID')

// Cost-incurring options stay off until quota, model availability and approval are confirmed.
param enableGpu = false
param deployFoundryModel = false
