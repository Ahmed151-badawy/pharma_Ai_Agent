// Doesy on Azure: API (with the MCP server) and web page on Container Apps, stock in PostgreSQL Flexible Server.
// deploy.sh runs this. Both apps may scale to zero, so an idle demo costs next to nothing apart from the database.
targetScope = 'resourceGroup'

@description('Short name, used for everything that is created.')
@minLength(3)
@maxLength(16)
param name string = 'doesy'
param location string = resourceGroup().location
@description('Published by .github/workflows/cd.yml. The packages must be public.')
param imageRepository string = 'ghcr.io/ahmed151-badawy/pharma_ai_agent'
param imageTag string = 'latest'
@description('1 keeps the API warm: no wait of about a minute for the first visitor, but it then runs around the clock.')
@allowed([0, 1])
param minReplicas int = 0

@secure()
param groqApiKey string
@secure()
@minLength(32)
param jwtSecret string
@secure()
@minLength(12)
param adminPassword string
@secure()
@minLength(16)
param databasePassword string
@secure()
@minLength(16)
param readonlyDatabasePassword string

var suffix = uniqueString(resourceGroup().id)
var databaseUser = 'doesy'
var databaseName = 'pharma_inventory'
var apiName = '${name}-api'

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${name}-logs'
  location: location
  properties: { sku: { name: 'PerGB2018' }, retentionInDays: 30, workspaceCapping: { dailyQuotaGb: 1 } }
}

resource environment 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${name}-env'
  location: location
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: { customerId: logs.properties.customerId, sharedKey: logs.listKeys().primarySharedKey }
    }
    workloadProfiles: [{ name: 'Consumption', workloadProfileType: 'Consumption' }]
  }
}

resource database 'Microsoft.DBforPostgreSQL/flexibleServers@2024-08-01' = {
  name: '${name}-db-${suffix}'
  location: location
  sku: { name: 'Standard_B1ms', tier: 'Burstable' } // the size in Azure's free offer
  properties: {
    version: '16'
    administratorLogin: databaseUser
    administratorLoginPassword: databasePassword
    storage: { storageSizeGB: 32, autoGrow: 'Disabled' }
    backup: { backupRetentionDays: 7, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
  }

  resource inventory 'databases' = {
    name: databaseName
  }

  // Start and end 0.0.0.0 means: from inside Azure only. The password and TLS still apply.
  resource fromAzure 'firewallRules' = {
    name: 'from-azure'
    properties: { startIpAddress: '0.0.0.0', endIpAddress: '0.0.0.0' }
  }
}

resource api 'Microsoft.App/containerApps@2024-03-01' = {
  name: apiName
  location: location
  dependsOn: [database::inventory, database::fromAzure]
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: {
      ingress: { external: true, targetPort: 8000, allowInsecure: false }
      secrets: [
        { name: 'groq-api-key', value: groqApiKey }
        { name: 'jwt-secret', value: jwtSecret }
        { name: 'admin-password', value: adminPassword }
        { name: 'database-password', value: databasePassword }
        { name: 'readonly-database-password', value: readonlyDatabasePassword }
      ]
    }
    template: {
      containers: [
        {
          name: 'api'
          image: '${imageRepository}-api:${imageTag}'
          resources: { cpu: json('1.0'), memory: '2Gi' } // the embedding model runs in here
          env: [
            { name: 'DB_HOST', value: database.properties.fullyQualifiedDomainName }
            { name: 'DB_NAME', value: databaseName }
            { name: 'DB_USER', value: databaseUser }
            { name: 'DB_PASSWORD', secretRef: 'database-password' }
            { name: 'READONLY_DB_PASSWORD', secretRef: 'readonly-database-password' }
            { name: 'PGSSLMODE', value: 'require' }
            { name: 'GROQ_API_KEY', secretRef: 'groq-api-key' }
            { name: 'JWT_SECRET', secretRef: 'jwt-secret' }
            { name: 'ADMIN_USERNAME', value: 'admin' }
            { name: 'ADMIN_PASSWORD', secretRef: 'admin-password' }
            { name: 'SEED_DEMO_DATA', value: 'true' }
            { name: 'PUBLIC_URL', value: 'https://${apiName}.${environment.properties.defaultDomain}' }
            { name: 'FORWARDED_ALLOW_IPS', value: '*' } // only the environment's own proxy can reach the container
          ]
          probes: [
            { type: 'Startup', httpGet: { path: '/health', port: 8000 }, periodSeconds: 10, failureThreshold: 30, timeoutSeconds: 5 }
            { type: 'Readiness', httpGet: { path: '/ready', port: 8000 }, periodSeconds: 15, failureThreshold: 4, timeoutSeconds: 5 }
            { type: 'Liveness', httpGet: { path: '/health', port: 8000 }, periodSeconds: 30, failureThreshold: 3, timeoutSeconds: 5 }
          ]
        }
      ]
      // One replica at most: conversations and uploaded documents live in the container (docs/DEPLOYMENT.md, known limits).
      scale: { minReplicas: minReplicas, maxReplicas: 1 }
    }
  }
}

resource web 'Microsoft.App/containerApps@2024-03-01' = {
  name: '${name}-web'
  location: location
  properties: {
    managedEnvironmentId: environment.id
    workloadProfileName: 'Consumption'
    configuration: { ingress: { external: true, targetPort: 8501, allowInsecure: false } }
    template: {
      containers: [
        {
          name: 'web'
          image: '${imageRepository}-web:${imageTag}'
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: [{ name: 'API_URL', value: 'https://${api.properties.configuration.ingress.fqdn}' }]
        }
      ]
      scale: { minReplicas: 0, maxReplicas: 1 }
    }
  }
}

output apiUrl string = 'https://${api.properties.configuration.ingress.fqdn}'
output webUrl string = 'https://${web.properties.configuration.ingress.fqdn}'
