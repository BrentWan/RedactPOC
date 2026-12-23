// DRAFT - REVIEW ONLY. Not validated against Azure, never deployed. See DEPLOY-REVIEW.md.
// Enterprise redaction pilot, dev tenant, resource-group scope. Separate from the existing POC resources.
// Managed identity only: no keys, SAS tokens or connection strings anywhere in this template.
targetScope = 'resourceGroup'

@description('Short lowercase prefix used in resource names (3-10 chars). Example placeholder only.')
@minLength(3)
@maxLength(10)
param namePrefix string

@description('Region for all resources.')
param location string = 'uksouth'

@description('Log Analytics daily ingestion cap in GB. Whole GB, at least 1. Once reached, ingestion stops until the daily reset.')
@minValue(1)
param dailyCapGb int = 1

@description('Log Analytics / App Insights retention in days.')
@minValue(30)
@maxValue(730)
param logRetentionDays int = 30

@description('Admission table name in the Enterprise storage account.')
param admissionTableName string = 'enterpriseadmission'

@description('Work queue name in the Enterprise storage account.')
param workQueueName string = 'enterprise-work'

@description('Work blob container name in the Enterprise storage account.')
param workContainerName string = 'enterprise-work'

@description('Table holding Enterprise job claims, fences and write intents.')
param jobsTableName string = 'enterprisejobs'

@description('Container holding the frozen per-run rules and list snapshots (read-only for workers).')
param snapshotContainerName string = 'enterprise-snapshots'

@description('Container holding the run marker blob that workers read (read-only for workers).')
param coordinationContainerName string = 'enterprise-coordination'

@description('Python runtime version for both apps. Confirm it is supported on Flex Consumption before deploying.')
param pythonVersion string = '3.12'

@description('Flex Consumption instance memory (MB) for the coordinator.')
@allowed([512, 2048, 4096])
param coordinatorInstanceMemoryMB int = 2048

@description('Flex Consumption instance memory (MB) for the worker.')
@allowed([512, 2048, 4096])
param workerInstanceMemoryMB int = 4096

@description('Upper bound on scale-out for the coordinator.')
@minValue(1)
@maxValue(1000)
param coordinatorMaxInstances int = 40

@description('Upper bound on scale-out for the worker. Keep low until AI quota and Graph throttling are measured.')
@minValue(1)
@maxValue(1000)
param workerMaxInstances int = 40

@description('Send storage data-plane diagnostic logs to Log Analytics (adds ingestion cost).')
param enableStorageDiagnostics bool = true

@description('Tags applied to every resource.')
param tags object = {
  workload: 'redact-enterprise-pilot'
  status: 'draft-review-only'
}

var suffix = take(uniqueString(resourceGroup().id), 6)
var enterpriseStorageName = toLower('${namePrefix}ent${suffix}')
var hostStorageName = toLower('${namePrefix}host${suffix}')
var logName = 'log-${namePrefix}-ent-${suffix}'
var appInsightsName = 'appi-${namePrefix}-ent-${suffix}'
var coordinatorAppName = 'func-${namePrefix}-coord-${suffix}'
var workerAppName = 'func-${namePrefix}-work-${suffix}'
var coordinatorIdentityName = 'id-${namePrefix}-coord-${suffix}'
var workerIdentityName = 'id-${namePrefix}-work-${suffix}'

// Built-in role definition IDs (global GUIDs).
var roles = {
  storageBlobDataOwner: 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b'
  storageTableDataContributor: '0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3'
  storageBlobDataReader: '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1'
  storageQueueDataReader: '19e7f393-937e-4f77-808e-94535e297925'
  storageQueueDataMessageProcessor: '8a0f0c08-91a1-4084-bc3d-661d67233fed'
  monitoringMetricsPublisher: '3913510d-42f4-4e42-8a64-420c390055eb'
}

// ---------------------------------------------------------------- Identities
resource coordinatorIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: coordinatorIdentityName
  location: location
  tags: tags
}

resource workerIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: workerIdentityName
  location: location
  tags: tags
}

// ---------------------------------------------------------------- Monitoring
resource logWorkspace 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: logName
  location: location
  tags: tags
  properties: {
    sku: {
      name: 'PerGB2018'
    }
    retentionInDays: logRetentionDays
    workspaceCapping: {
      dailyQuotaGb: dailyCapGb
    }
  }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: appInsightsName
  location: location
  kind: 'web'
  tags: tags
  properties: {
    Application_Type: 'web'
    WorkspaceResourceId: logWorkspace.id
    DisableLocalAuth: true
    RetentionInDays: logRetentionDays
  }
}

// ---------------------------------------------------------------- Enterprise storage (data)
resource enterpriseStorage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: enterpriseStorageName
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  tags: tags
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      bypass: 'AzureServices'
      defaultAction: 'Allow'
    }
  }
}

resource enterpriseTableService 'Microsoft.Storage/storageAccounts/tableServices@2023-05-01' = {
  parent: enterpriseStorage
  name: 'default'
}

resource admissionTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: enterpriseTableService
  name: admissionTableName
}

resource enterpriseQueueService 'Microsoft.Storage/storageAccounts/queueServices@2023-05-01' = {
  parent: enterpriseStorage
  name: 'default'
}

resource workQueue 'Microsoft.Storage/storageAccounts/queueServices/queues@2023-05-01' = {
  parent: enterpriseQueueService
  name: workQueueName
}

resource enterpriseBlobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: enterpriseStorage
  name: 'default'
}

resource workContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: enterpriseBlobService
  name: workContainerName
  properties: {
    publicAccess: 'None'
  }
}

resource jobsTable 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' = {
  parent: enterpriseTableService
  name: jobsTableName
}

resource snapshotContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: enterpriseBlobService
  name: snapshotContainerName
  properties: {
    publicAccess: 'None'
  }
}

resource coordinationContainer 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: enterpriseBlobService
  name: coordinationContainerName
  properties: {
    publicAccess: 'None'
  }
}

// ---------------------------------------------------------------- Host storage (Functions host + Flex deployment packages)
// Kept separate so the host roles (Blob Data Owner, Table Data Contributor) never reach the admission table.
resource hostStorage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: hostStorageName
  location: location
  kind: 'StorageV2'
  sku: {
    name: 'Standard_LRS'
  }
  tags: tags
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
    publicNetworkAccess: 'Enabled'
    networkAcls: {
      bypass: 'AzureServices'
      defaultAction: 'Allow'
    }
  }
}

resource hostBlobService 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: hostStorage
  name: 'default'
}

resource coordinatorPackages 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: hostBlobService
  name: 'app-package-coordinator'
  properties: {
    publicAccess: 'None'
  }
}

resource workerPackages 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: hostBlobService
  name: 'app-package-worker'
  properties: {
    publicAccess: 'None'
  }
}

// ---------------------------------------------------------------- Hosting (Flex Consumption, Linux)
resource coordinatorPlan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-${namePrefix}-coord-${suffix}'
  location: location
  kind: 'functionapp'
  tags: tags
  sku: {
    tier: 'FlexConsumption'
    name: 'FC1'
  }
  properties: {
    reserved: true
  }
}

resource workerPlan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: 'plan-${namePrefix}-work-${suffix}'
  location: location
  kind: 'functionapp'
  tags: tags
  sku: {
    tier: 'FlexConsumption'
    name: 'FC1'
  }
  properties: {
    reserved: true
  }
}

var commonSettings = {
  AzureWebJobsStorage__accountName: hostStorage.name
  AzureWebJobsStorage__credential: 'managedidentity'
  APPLICATIONINSIGHTS_CONNECTION_STRING: appInsights.properties.ConnectionString
}

// ADMISSION_AUTHENTICATION* settings are deliberately NOT set: admission stays disabled (503) until validated.
resource coordinatorApp 'Microsoft.Web/sites@2024-04-01' = {
  name: coordinatorAppName
  location: location
  kind: 'functionapp,linux'
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${coordinatorIdentity.id}': {}
    }
  }
  properties: {
    serverFarmId: coordinatorPlan.id
    httpsOnly: true
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${hostStorage.properties.primaryEndpoints.blob}${coordinatorPackages.name}'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: coordinatorIdentity.id
          }
        }
      }
      scaleAndConcurrency: {
        maximumInstanceCount: coordinatorMaxInstances
        instanceMemoryMB: coordinatorInstanceMemoryMB
      }
      runtime: {
        name: 'python'
        version: pythonVersion
      }
    }
  }
}

resource coordinatorSettings 'Microsoft.Web/sites/config@2024-04-01' = {
  parent: coordinatorApp
  name: 'appsettings'
  properties: union(commonSettings, {
    AzureWebJobsStorage__clientId: coordinatorIdentity.properties.clientId
    APPLICATIONINSIGHTS_AUTHENTICATION_STRING: 'ClientId=${coordinatorIdentity.properties.clientId};Authorization=AAD'
    // Names below are placeholders until the coordinator code reads identity-based storage settings.
    EnterpriseStorage__tableServiceUri: enterpriseStorage.properties.primaryEndpoints.table
    EnterpriseStorage__credential: 'managedidentity'
    EnterpriseStorage__clientId: coordinatorIdentity.properties.clientId
    ADMISSION_TABLE_NAME: admissionTable.name
  })
}

resource workerApp 'Microsoft.Web/sites@2024-04-01' = {
  name: workerAppName
  location: location
  kind: 'functionapp,linux'
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: {
      '${workerIdentity.id}': {}
    }
  }
  properties: {
    serverFarmId: workerPlan.id
    httpsOnly: true
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
    }
    functionAppConfig: {
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${hostStorage.properties.primaryEndpoints.blob}${workerPackages.name}'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: workerIdentity.id
          }
        }
      }
      scaleAndConcurrency: {
        maximumInstanceCount: workerMaxInstances
        instanceMemoryMB: workerInstanceMemoryMB
      }
      runtime: {
        name: 'python'
        version: pythonVersion
      }
    }
  }
}

// Worker settings. ENTERPRISE_WORKER_ENABLED and ENTERPRISE_SWEEPER_ENABLED stay "false" until deliberately turned on.
// APRYSE_LICENSE_KEY, the AI key and ENTERPRISE_SWEEPER_RUN_ID are intentionally NOT set here (set after deploy; no secrets in templates).
resource workerSettings 'Microsoft.Web/sites/config@2024-04-01' = {
  parent: workerApp
  name: 'appsettings'
  properties: union(commonSettings, {
    AzureWebJobsStorage__clientId: workerIdentity.properties.clientId
    APPLICATIONINSIGHTS_AUTHENTICATION_STRING: 'ClientId=${workerIdentity.properties.clientId};Authorization=AAD'
    EnterpriseQueue__queueServiceUri: enterpriseStorage.properties.primaryEndpoints.queue
    EnterpriseQueue__credential: 'managedidentity'
    EnterpriseQueue__clientId: workerIdentity.properties.clientId
    ENTERPRISE_WORK_QUEUE_NAME: workQueue.name
    ENTERPRISE_WORKER_ENABLED: 'false'
    ENTERPRISE_SWEEPER_ENABLED: 'false'
    EnterpriseStorage__tableServiceUri: enterpriseStorage.properties.primaryEndpoints.table
    EnterpriseStorage__credential: 'managedidentity'
    EnterpriseStorage__clientId: workerIdentity.properties.clientId
    ENTERPRISE_JOBS_TABLE_NAME: jobsTable.name
    EnterpriseSnapshots__blobServiceUri: enterpriseStorage.properties.primaryEndpoints.blob
    EnterpriseSnapshots__credential: 'managedidentity'
    EnterpriseSnapshots__clientId: workerIdentity.properties.clientId
    ENTERPRISE_SNAPSHOT_CONTAINER_NAME: snapshotContainer.name
    EnterpriseCoordination__blobServiceUri: enterpriseStorage.properties.primaryEndpoints.blob
    EnterpriseCoordination__credential: 'managedidentity'
    EnterpriseCoordination__clientId: workerIdentity.properties.clientId
    ENTERPRISE_COORDINATION_CONTAINER: coordinationContainer.name
    ENTERPRISE_COORDINATION_BLOB: 'processing.lock'
    ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS: '30'
    ENTERPRISE_HEARTBEAT_LEASE_SECONDS: '300'
    ENTERPRISE_MAX_EXTERNAL_WRITE_SECONDS: '120'
    ENTERPRISE_CLOCK_SKEW_SECONDS: '30'
  })
}

// ---------------------------------------------------------------- Custom table role (no delete)
// No built-in role allows table entity insert/update without delete. DataActions mirror
// Redact Coordinator\storage_access_preview.py; exact names and conditional-update behaviour are unverified.
resource tableAdmissionRole 'Microsoft.Authorization/roleDefinitions@2022-04-01' = {
  name: guid(resourceGroup().id, 'redact-enterprise-admission-table-writer')
  properties: {
    roleName: 'Redact Enterprise Admission Table Writer (${namePrefix}-${suffix})'
    description: 'Read, add and update entities in the admission table. No delete, no table create/delete.'
    type: 'CustomRole'
    assignableScopes: [
      resourceGroup().id
    ]
    permissions: [
      {
        actions: []
        notActions: []
        dataActions: [
          'Microsoft.Storage/storageAccounts/tableServices/tables/entities/read'
          'Microsoft.Storage/storageAccounts/tableServices/tables/entities/add/action'
          'Microsoft.Storage/storageAccounts/tableServices/tables/entities/update/action'
        ]
        notDataActions: []
      }
    ]
  }
}

// ---------------------------------------------------------------- Role assignments
// Coordinator -> admission table only (table scope). Worker has NO assignment on the Enterprise table.
resource coordinatorTableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: admissionTable
  name: guid(admissionTable.id, coordinatorIdentity.id, tableAdmissionRole.id)
  properties: {
    roleDefinitionId: tableAdmissionRole.id
    principalId: coordinatorIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// Worker -> jobs table (table scope, no-delete custom role), snapshots and coordination (container scope, read only).
resource workerJobsTableRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: jobsTable
  name: guid(jobsTable.id, workerIdentity.id, tableAdmissionRole.id)
  properties: {
    roleDefinitionId: tableAdmissionRole.id
    principalId: workerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerSnapshotReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: snapshotContainer
  name: guid(snapshotContainer.id, workerIdentity.id, roles.storageBlobDataReader)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageBlobDataReader)
    principalId: workerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerCoordinationReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: coordinationContainer
  name: guid(coordinationContainer.id, workerIdentity.id, roles.storageBlobDataReader)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageBlobDataReader)
    principalId: workerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// Worker -> work queue only (queue scope): trigger needs Reader + Message Processor.
resource workerQueueReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workQueue
  name: guid(workQueue.id, workerIdentity.id, roles.storageQueueDataReader)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageQueueDataReader)
    principalId: workerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource workerQueueProcessor 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workQueue
  name: guid(workQueue.id, workerIdentity.id, roles.storageQueueDataMessageProcessor)
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageQueueDataMessageProcessor)
    principalId: workerIdentity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

// Host storage roles for both apps (separate account from the admission table).
resource hostBlobOwner 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (identity, i) in [coordinatorIdentity.id, workerIdentity.id]: {
    scope: hostStorage
    name: guid(hostStorage.id, identity, roles.storageBlobDataOwner)
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageBlobDataOwner)
      principalId: i == 0 ? coordinatorIdentity.properties.principalId : workerIdentity.properties.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

resource hostTableContributor 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (identity, i) in [coordinatorIdentity.id, workerIdentity.id]: {
    scope: hostStorage
    name: guid(hostStorage.id, identity, roles.storageTableDataContributor)
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.storageTableDataContributor)
      principalId: i == 0 ? coordinatorIdentity.properties.principalId : workerIdentity.properties.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

// App Insights Entra-only ingestion.
resource insightsPublisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = [
  for (identity, i) in [coordinatorIdentity.id, workerIdentity.id]: {
    scope: appInsights
    name: guid(appInsights.id, identity, roles.monitoringMetricsPublisher)
    properties: {
      roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.monitoringMetricsPublisher)
      principalId: i == 0 ? coordinatorIdentity.properties.principalId : workerIdentity.properties.principalId
      principalType: 'ServicePrincipal'
    }
  }
]

// ---------------------------------------------------------------- Diagnostic settings -> Log Analytics
resource coordinatorDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: coordinatorApp
  name: 'to-log-analytics'
  properties: {
    workspaceId: logWorkspace.id
    logs: [
      {
        category: 'FunctionAppLogs'
        enabled: true
      }
    ]
    metrics: [
      {
        category: 'AllMetrics'
        enabled: true
      }
    ]
  }
}

resource workerDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  scope: workerApp
  name: 'to-log-analytics'
  properties: {
    workspaceId: logWorkspace.id
    logs: [
      {
        category: 'FunctionAppLogs'
        enabled: true
      }
    ]
    metrics: [
      {
        category: 'AllMetrics'
        enabled: true
      }
    ]
  }
}

var storageLogCategories = [
  'StorageRead'
  'StorageWrite'
  'StorageDelete'
]

resource enterpriseTableDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (enableStorageDiagnostics) {
  scope: enterpriseTableService
  name: 'to-log-analytics'
  properties: {
    workspaceId: logWorkspace.id
    logs: [for category in storageLogCategories: {
      category: category
      enabled: true
    }]
    metrics: [
      {
        category: 'Transaction'
        enabled: true
      }
    ]
  }
}

resource enterpriseQueueDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (enableStorageDiagnostics) {
  scope: enterpriseQueueService
  name: 'to-log-analytics'
  properties: {
    workspaceId: logWorkspace.id
    logs: [for category in storageLogCategories: {
      category: category
      enabled: true
    }]
    metrics: [
      {
        category: 'Transaction'
        enabled: true
      }
    ]
  }
}

resource enterpriseBlobDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (enableStorageDiagnostics) {
  scope: enterpriseBlobService
  name: 'to-log-analytics'
  properties: {
    workspaceId: logWorkspace.id
    logs: [for category in storageLogCategories: {
      category: category
      enabled: true
    }]
    metrics: [
      {
        category: 'Transaction'
        enabled: true
      }
    ]
  }
}

// ---------------------------------------------------------------- Outputs (no secrets)
output enterpriseStorageAccountName string = enterpriseStorage.name
output hostStorageAccountName string = hostStorage.name
output coordinatorFunctionAppName string = coordinatorApp.name
output workerFunctionAppName string = workerApp.name
output coordinatorIdentityClientId string = coordinatorIdentity.properties.clientId
output coordinatorIdentityPrincipalId string = coordinatorIdentity.properties.principalId
output workerIdentityClientId string = workerIdentity.properties.clientId
output workerIdentityPrincipalId string = workerIdentity.properties.principalId
output logAnalyticsWorkspaceId string = logWorkspace.id
output admissionTableName string = admissionTable.name
