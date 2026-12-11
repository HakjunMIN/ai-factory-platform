using '../main.bicep'

// Short, budget-bounded validation run from an operator workstation without a VNet-connected host.
// Spot GPU nodes can be evicted at any time and there is no regular-price fallback. See docs/guides/09-validation.md.
// Values without defaults must be supplied through environment variables.
// Do not commit tenant-specific object IDs, email addresses, IP addresses or deployment outputs.
param location = readEnvironmentVariable('AZURE_LOCATION')
param namePrefix = readEnvironmentVariable('PLATFORM_PREFIX', 'aifpval')
param tags = {
  workload: 'ai-platform'
  environment: 'validation'
}

param vnetAddressPrefix = '10.40.0.0/16'
param aksSubnetPrefix = '10.40.0.0/22'
param privateEndpointSubnetPrefix = '10.40.4.0/24'
param apimSubnetPrefix = '10.40.5.0/24'

param privateServingHostname = readEnvironmentVariable('PRIVATE_SERVING_HOSTNAME')
param privateServingIp = '10.40.3.250'

param apimPublisherEmail = readEnvironmentVariable('APIM_PUBLISHER_EMAIL')
param apimPublisherName = readEnvironmentVariable('APIM_PUBLISHER_NAME', 'AI Platform Team')
param privateServingCaThumbprint = readEnvironmentVariable('PRIVATE_SERVING_CA_THUMBPRINT', '')
// Developer portal: publish the product after the first alias is published; the authorization server is created
// manually. See docs/guides/07-developer-portal.md.
param modelApiProductPublished = bool(readEnvironmentVariable('MODEL_API_PRODUCT_PUBLISHED', 'false'))
param testConsoleAuthorizationServer = readEnvironmentVariable('TEST_CONSOLE_AUTHORIZATION_SERVER', '')

param aksAdminGroupObjectId = readEnvironmentVariable('AKS_ADMIN_GROUP_OBJECT_ID')
param modelDeveloperGroupObjectId = readEnvironmentVariable('MODEL_DEVELOPER_GROUP_OBJECT_ID')

// Comma-separated public IPv4 CIDRs of the operator workstation, for example 203.0.113.10/32.
param operatorIpRanges = split(readEnvironmentVariable('OPERATOR_IP_RANGES'), ',')

// Smallest shape that still runs two-node distributed training and a RayService upgrade.
param aksTier = 'Free'
param systemMinCount = 1
param cpuMaxCount = 2
param storageSkuName = 'Standard_LRS'
param logDailyQuotaGb = 5

param enableGpu = true
param gpuPriority = 'Spot'
param trainMaxCount = 2
param serveMinCount = 0
param serveMaxCount = 2

param deployFoundryModel = true
param foundryDeploymentName = readEnvironmentVariable('FOUNDRY_DEPLOYMENT_NAME')
param foundryModelFormat = readEnvironmentVariable('FOUNDRY_MODEL_FORMAT', 'OpenAI')
param foundryModelName = readEnvironmentVariable('FOUNDRY_MODEL_NAME')
param foundryModelVersion = readEnvironmentVariable('FOUNDRY_MODEL_VERSION')
param foundryDeploymentSkuName = readEnvironmentVariable('FOUNDRY_DEPLOYMENT_SKU')
param foundryDeploymentCapacity = int(readEnvironmentVariable('FOUNDRY_DEPLOYMENT_CAPACITY'))
