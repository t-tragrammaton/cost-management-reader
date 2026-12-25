// Azure Cost Visibility Dashboard.
// Deploy into one resource group. Cost Management Reader is assigned at
// subscription scope through modules/subscription-cost-reader.bicep.

targetScope = 'resourceGroup'

@description('Azure region for regional resources. Defaults to the resource group region.')
param location string = resourceGroup().location

@description('Short prefix for resource names. Lowercase letters and numbers only.')
@minLength(3)
@maxLength(12)
param baseName string = 'costvis'

@description('Mailbox that the Logic App emails when DailyTotalCost exceeds the threshold. Not a secret.')
param alertEmail string

@description('Daily total cost that fires the log alert.')
param costAlertThreshold int = 50

@description('Log Analytics retention in days. Keep small for a free-tier demo.')
@minValue(30)
@maxValue(730)
param logRetentionDays int = 30

var suffix = take(uniqueString(resourceGroup().id, baseName), 8)
var namePrefix = toLower(baseName)
var functionAppName = '${namePrefix}-fn-${suffix}'
var storageName = 'st${take(namePrefix, 10)}${suffix}'
var tags = {
  project: 'cost-management-reader'
  environment: 'demo'
}

// Built-in role definition IDs
var monitoringMetricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'
var storageBlobDataOwnerRoleId = 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'
var storageQueueDataContributorRoleId = '974c5e8b-45b9-4653-ba55-5f855dd0fb88'
var storageTableDataContributorRoleId = '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-id-${suffix}'
  location: location
  tags: tags
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  tags: tags
  sku: {
    name: 'Standard_LRS'
  }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    supportsHttpsTrafficOnly: true
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      defaultAction: 'Allow'
      bypass: 'AzureServices'
    }
  }
}

resource blobDataOwner 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, identity.id, storageBlobDataOwnerRoleId)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageBlobDataOwnerRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource queueDataContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, identity.id, storageQueueDataContributorRoleId)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageQueueDataContributorRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource tableDataContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(storage.id, identity.id, storageTableDataContributorRoleId)
  scope: storage
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', storageTableDataContributorRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource logAnalytics 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${namePrefix}-logs-${suffix}'
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: logRetentionDays
    workspaceCapping: {
      dailyQuotaGb: 1
    }
    features: {
      enableLogAccessUsingOnlyResourcePermissions: true
    }
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${namePrefix}-ai-${suffix}'
  location: location
  tags: tags
  kind: 'web'
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logAnalytics.id
    IngestionMode: 'LogAnalytics'
    DisableLocalAuth: true
    publicNetworkAccessForIngestion: 'Enabled'
    publicNetworkAccessForQuery: 'Enabled'
  }
}

resource metricsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(appInsights.id, identity.id, monitoringMetricsPublisherRoleId)
  scope: appInsights
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisherRoleId)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

module costReader 'modules/subscription-cost-reader.bicep' = {
  name: 'cost-management-reader'
  scope: subscription()
  params: {
    principalId: identity.properties.principalId
  }
}

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: '${namePrefix}-plan-${suffix}'
  location: location
  tags: tags
  kind: 'linux'
  sku: {
    name: 'Y1'
    tier: 'Dynamic'
  }
  properties: {
    reserved: true
  }
}

resource functionApp 'Microsoft.Web/sites@2024-04-01' = {
  name: functionAppName
  location: location
  tags: tags
  kind: 'functionapp,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${identity.id}': {}
    }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    clientAffinityEnabled: false
    publicNetworkAccess: 'Enabled'
    siteConfig: {
      linuxFxVersion: 'Python|3.11'
      ftpsState: 'Disabled'
      minTlsVersion: '1.2'
      http20Enabled: true
      functionAppScaleLimit: 1
      appSettings: [
        {
          name: 'FUNCTIONS_EXTENSION_VERSION'
          value: '~4'
        }
        {
          name: 'FUNCTIONS_WORKER_RUNTIME'
          value: 'python'
        }
        {
          name: 'AzureWebJobsFeatureFlags'
          value: 'EnableWorkerIndexing'
        }
        {
          name: 'AzureWebJobsStorage__accountName'
          value: storage.name
        }
        {
          name: 'AzureWebJobsStorage__credential'
          value: 'managedidentity'
        }
        {
          name: 'AzureWebJobsStorage__clientId'
          value: identity.properties.clientId
        }
        {
          name: 'APPLICATIONINSIGHTS_CONNECTION_STRING'
          value: appInsights.properties.ConnectionString
        }
        {
          name: 'APPLICATIONINSIGHTS_AUTHENTICATION_STRING'
          value: 'Authorization=AAD;ClientId=${identity.properties.clientId}'
        }
        {
          name: 'AZURE_CLIENT_ID'
          value: identity.properties.clientId
        }
        {
          name: 'AZURE_SUBSCRIPTION_ID'
          value: subscription().subscriptionId
        }
        {
          name: 'SCM_DO_BUILD_DURING_DEPLOYMENT'
          value: 'true'
        }
        {
          name: 'ENABLE_ORYX_BUILD'
          value: 'true'
        }
      ]
    }
  }
  dependsOn: [
    blobDataOwner
    queueDataContributor
    tableDataContributor
    metricsPublisher
    costReader
  ]
}

resource office365Connection 'Microsoft.Web/connections@2016-06-01' = {
  name: '${namePrefix}-office365'
  location: location
  tags: tags
  properties: {
    displayName: 'Office 365 placeholder — authorize in the portal after deploy'
    api: {
      id: subscriptionResourceId('Microsoft.Web/locations/managedApis', location, 'office365')
    }
    parameterValues: {}
  }
}

resource logicApp 'Microsoft.Logic/workflows@2019-05-01' = {
  name: '${namePrefix}-alert-${suffix}'
  location: location
  tags: tags
  properties: {
    state: 'Enabled'
    definition: {
      '$schema': 'https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#'
      contentVersion: '1.0.0.0'
      parameters: {
        '$connections': {
          defaultValue: {}
          type: 'Object'
        }
      }
      triggers: {
        manual: {
          type: 'Request'
          kind: 'Http'
          inputs: {
            schema: {}
          }
        }
      }
      actions: {
        Parse_JSON: {
          type: 'ParseJson'
          inputs: {
            content: '@triggerBody()'
            schema: {
              type: 'object'
              properties: {
                schemaId: {
                  type: 'string'
                }
                data: {
                  type: 'object'
                  properties: {
                    essentials: {
                      type: 'object'
                    }
                    alertContext: {
                      type: 'object'
                    }
                  }
                }
              }
            }
          }
        }
        Send_email: {
          type: 'ApiConnection'
          runAfter: {
            Parse_JSON: [
              'Succeeded'
            ]
          }
          inputs: {
            host: {
              connection: {
                name: '@parameters(\'$connections\')[\'office365\'][\'connectionId\']'
              }
            }
            method: 'post'
            path: '/v2/Mail'
            body: {
              To: alertEmail
              Subject: 'Azure cost alert: DailyTotalCost exceeded threshold'
              Body: '<p>DailyTotalCost exceeded the configured threshold.</p><p>Alert rule: @{body(\'Parse_JSON\')?[\'data\']?[\'essentials\']?[\'alertRule\']}</p><p>Condition: @{body(\'Parse_JSON\')?[\'data\']?[\'essentials\']?[\'monitorCondition\']}</p><p>Severity: @{body(\'Parse_JSON\')?[\'data\']?[\'essentials\']?[\'severity\']}</p><p>Fired: @{body(\'Parse_JSON\')?[\'data\']?[\'essentials\']?[\'firedDateTime\']}</p><p>Threshold: ${costAlertThreshold}</p>'
              Importance: 'High'
            }
          }
        }
      }
      outputs: {}
    }
    parameters: {
      '$connections': {
        value: {
          office365: {
            connectionId: office365Connection.id
            connectionName: office365Connection.name
            id: subscriptionResourceId('Microsoft.Web/locations/managedApis', location, 'office365')
          }
        }
      }
    }
  }
}

resource actionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: '${namePrefix}-ag-${suffix}'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'costalert'
    enabled: true
    webhookReceivers: [
      {
        name: 'costLogicApp'
        serviceUri: listCallbackUrl('${logicApp.id}/triggers/manual', '2019-05-01').value
        useCommonAlertSchema: true
      }
    ]
  }
}

resource costAlert 'Microsoft.Insights/scheduledQueryRules@2023-12-01' = {
  name: '${namePrefix}-daily-cost'
  location: location
  tags: tags
  properties: {
    displayName: 'DailyTotalCost exceeds ${costAlertThreshold}'
    description: 'Fires when yesterday DailyTotalCost custom metric is greater than ${costAlertThreshold}.'
    severity: 2
    enabled: true
    evaluationFrequency: 'PT1H'
    windowSize: 'P1D'
    skipQueryValidation: true
    scopes: [
      appInsights.id
    ]
    autoMitigate: true
    criteria: {
      allOf: [
        {
          query: '''
customMetrics
| where name == "DailyTotalCost"
| summarize AggregatedValue = max(value) by bin(timestamp, 1h)
'''
          timeAggregation: 'Maximum'
          metricMeasureColumn: 'AggregatedValue'
          operator: 'GreaterThan'
          threshold: costAlertThreshold
          failingPeriods: {
            numberOfEvaluationPeriods: 1
            minFailingPeriodsToAlert: 1
          }
        }
      ]
    }
    actions: {
      actionGroups: [
        actionGroup.id
      ]
    }
  }
}

var workbookData = {
  version: 'Notebook/1.0'
  items: [
    {
      type: 1
      content: {
        json: '# Azure Cost Visibility\n\nDailyTotalCost is yesterday\'s subscription ActualCost. CostByService splits that total by ServiceName. Points appear after the 08:00 timer publishes metrics to Application Insights. Cost Management data can lag 8–24 hours.\n'
      }
      name: 'intro'
    }
    {
      type: 3
      content: {
        version: 'KqlItem/1.0'
        query: 'customMetrics\n| where name == "DailyTotalCost"\n| summarize DailyTotalCost = max(value) by bin(timestamp, 1d)\n| order by timestamp asc'
        size: 0
        title: 'DailyTotalCost'
        timeContext: {
          durationMs: 2592000000
        }
        queryType: 0
        resourceType: 'microsoft.insights/components'
        visualization: 'timechart'
      }
      name: 'daily-total-cost'
    }
    {
      type: 3
      content: {
        version: 'KqlItem/1.0'
        query: 'customMetrics\n| where name == "CostByService"\n| extend ServiceName = tostring(customDimensions.ServiceName)\n| summarize Cost = max(value) by ServiceName, bin(timestamp, 1d)\n| summarize Cost = sum(Cost) by ServiceName\n| order by Cost desc'
        size: 0
        title: 'CostByService'
        timeContext: {
          durationMs: 2592000000
        }
        queryType: 0
        resourceType: 'microsoft.insights/components'
        visualization: 'piechart'
      }
      name: 'cost-by-service'
    }
  ]
  fallbackResourceIds: [
    appInsights.id
  ]
  '$schema': 'https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json'
}

resource workbook 'Microsoft.Insights/workbooks@2023-06-01' = {
  name: guid(resourceGroup().id, 'cost-visibility-workbook', baseName)
  location: location
  tags: tags
  kind: 'shared'
  properties: {
    displayName: 'Azure Cost Visibility'
    category: 'workbook'
    sourceId: appInsights.id
    version: '1.0'
    serializedData: string(workbookData)
  }
}

output resourceGroupName string = resourceGroup().name
output functionAppName string = functionApp.name
output storageAccountName string = storage.name
output appInsightsName string = appInsights.name
output logAnalyticsName string = logAnalytics.name
output logicAppName string = logicApp.name
output workbookResourceId string = workbook.id
output identityClientId string = identity.properties.clientId
output identityPrincipalId string = identity.properties.principalId
output costAlertThreshold int = costAlertThreshold
