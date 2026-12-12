// Deployed after APIM, Key Vault and AKS: monitoring.bicep cannot reference them because APIM consumes its outputs.
param location string
param namePrefix string
param tags object

@description('Email addresses notified by every platform alert. Empty still records alerts in Azure Monitor.')
param emailReceivers array

param apimName string
param keyVaultName string
param monitorWorkspaceId string
param clusterId string
param clusterName string

param serverErrorsPer5Minutes int
param backendDurationMs int
param throttledPer5Minutes int
param servingWaitingRequests int
param trainingQueueMinutes int

resource apim 'Microsoft.ApiManagement/service@2024-05-01' existing = {
  name: apimName
}

resource vault 'Microsoft.KeyVault/vaults@2024-11-01' existing = {
  name: keyVaultName
}

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: '${namePrefix}-platform-ag'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: take('${namePrefix}ops', 12)
    enabled: true
    emailReceivers: [
      for (address, index) in emailReceivers: {
        name: 'email-${index}'
        emailAddress: address
        useCommonAlertSchema: true
      }
    ]
  }
}

var metricCriteria = 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'

// The response-code category dimension has no documented value format, so codes are listed explicitly.
resource serverErrors 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: '${namePrefix}-model-api-5xx'
  location: 'global'
  tags: tags
  properties: {
    description: 'Model API returned 5xx responses from APIM or a backend. Initial level, not an SLO.'
    severity: 2
    enabled: true
    scopes: [
      apim.id
    ]
    evaluationFrequency: 'PT1M'
    windowSize: 'PT5M'
    autoMitigate: true
    criteria: {
      'odata.type': metricCriteria
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'ServerErrors'
          metricNamespace: 'Microsoft.ApiManagement/service'
          metricName: 'Requests'
          dimensions: [
            {
              name: 'GatewayResponseCode'
              operator: 'Include'
              values: [
                '500'
                '501'
                '502'
                '503'
                '504'
              ]
            }
          ]
          operator: 'GreaterThan'
          threshold: serverErrorsPer5Minutes
          timeAggregation: 'Total'
        }
      ]
    }
    actions: [
      {
        actionGroupId: actionGroup.id
      }
    ]
  }
}

// 429 covers the APIM per-caller rate limit and backend quota responses passed through to the caller.
resource throttled 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: '${namePrefix}-model-api-429'
  location: 'global'
  tags: tags
  properties: {
    description: 'Model API returned 429 (rate limit or backend quota). Initial level, not an SLO.'
    severity: 3
    enabled: true
    scopes: [
      apim.id
    ]
    evaluationFrequency: 'PT1M'
    windowSize: 'PT5M'
    autoMitigate: true
    criteria: {
      'odata.type': metricCriteria
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'Throttled'
          metricNamespace: 'Microsoft.ApiManagement/service'
          metricName: 'Requests'
          dimensions: [
            {
              name: 'GatewayResponseCode'
              operator: 'Include'
              values: [
                '429'
              ]
            }
          ]
          operator: 'GreaterThan'
          threshold: throttledPer5Minutes
          timeAggregation: 'Total'
        }
      ]
    }
    actions: [
      {
        actionGroupId: actionGroup.id
      }
    ]
  }
}

// Streaming responses count until the last token, so this tracks full generation time, not TTFT.
resource backendLatency 'Microsoft.Insights/metricAlerts@2018-03-01' = {
  name: '${namePrefix}-model-api-backend-latency'
  location: 'global'
  tags: tags
  properties: {
    description: 'Average model backend duration is high. Initial level, not an SLO.'
    severity: 3
    enabled: true
    scopes: [
      apim.id
    ]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    autoMitigate: true
    criteria: {
      'odata.type': metricCriteria
      allOf: [
        {
          criterionType: 'StaticThresholdCriterion'
          name: 'BackendDuration'
          metricNamespace: 'Microsoft.ApiManagement/service'
          metricName: 'BackendDuration'
          operator: 'GreaterThan'
          threshold: backendDurationMs
          timeAggregation: 'Average'
        }
      ]
    }
    actions: [
      {
        actionGroupId: actionGroup.id
      }
    ]
  }
}

// Training GPUs run near 100% by design, so serving saturation is measured as vLLM requests queueing per model.
resource clusterAlerts 'Microsoft.AlertsManagement/prometheusRuleGroups@2023-03-01' = {
  name: '${namePrefix}-platform-alerts'
  location: location
  tags: tags
  properties: {
    description: 'Serving saturation and training queue alerts. Initial levels, not SLOs.'
    enabled: true
    clusterName: clusterName
    scopes: [
      monitorWorkspaceId
      clusterId
    ]
    interval: 'PT1M'
    rules: [
      {
        alert: 'ServingRequestsWaiting'
        expression: 'max by (cluster, model_name) (ray_vllm_num_requests_waiting_1) > ${servingWaitingRequests}'
        for: 'PT10M'
        severity: 3
        enabled: true
        annotations: {
          description: 'vLLM requests are queueing for {{ $labels.model_name }}. Serving GPUs are saturated; add RayService replicas or servepool nodes.'
        }
        resolveConfiguration: {
          autoResolved: true
          timeToResolve: 'PT10M'
        }
        actions: [
          {
            actionGroupId: actionGroup.id
          }
        ]
      }
      {
        alert: 'TrainingWorkloadsPending'
        expression: 'sum by (cluster, cluster_queue) (kueue_pending_workloads) > 0'
        for: 'PT${trainingQueueMinutes}M'
        severity: 3
        enabled: true
        annotations: {
          description: 'Workloads in ClusterQueue {{ $labels.cluster_queue }} are waiting for quota. Check kueue_pending_workloads by status.'
        }
        resolveConfiguration: {
          autoResolved: true
          timeToResolve: 'PT10M'
        }
        actions: [
          {
            actionGroupId: actionGroup.id
          }
        ]
      }
    ]
  }
}

// Azure Monitor alerts are an Event Grid destination only for Key Vault events.
resource vaultEvents 'Microsoft.EventGrid/systemTopics@2025-02-15' = {
  name: '${namePrefix}-kv-events'
  location: location
  tags: tags
  properties: {
    source: vault.id
    topicType: 'Microsoft.KeyVault.vaults'
  }
}

resource certificateExpiry 'Microsoft.EventGrid/systemTopics/eventSubscriptions@2025-02-15' = {
  parent: vaultEvents
  name: 'certificate-expiry'
  properties: {
    eventDeliverySchema: 'CloudEventSchemaV1_0'
    filter: {
      includedEventTypes: [
        'Microsoft.KeyVault.CertificateNearExpiry'
        'Microsoft.KeyVault.CertificateExpired'
      ]
    }
    destination: {
      endpointType: 'MonitorAlert'
      properties: {
        severity: 'Sev2'
        description: 'A Key Vault certificate is near expiry or expired. Renew the serving certificate (guide 05).'
        actionGroups: [
          actionGroup.id
        ]
      }
    }
  }
}
