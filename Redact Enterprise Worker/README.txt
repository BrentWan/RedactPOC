RedactIT Enterprise worker Function App (draft, local only)
===========================================================

Python 3.12, Azure Functions v2 model, Flex Consumption (Linux). Not deployed, not validated in Azure.
Wraps the Enterprise worker library in ..\Redact POC (claim, fence, write guard, heartbeat, sweeper).

Entry points
  enterprise_work     queue trigger, connection EnterpriseQueue, queue %ENTERPRISE_WORK_QUEUE_NAME%.
                      One message per invocation (host.json batchSize 1).
  enterprise_sweeper  timer (every 5 minutes); quarantines suspect claims for ONE run; never retries.

Disabled by default
  ENTERPRISE_WORKER_ENABLED must be exactly "true". Otherwise the queue function raises, nothing is
  read or written, and the message is retried then poisoned after maxDequeueCount (5). To keep
  messages untouched, also set AzureWebJobs.enterprise_work.Disabled=true (the host stops polling).
  ENTERPRISE_SWEEPER_ENABLED must be exactly "true" for the sweeper; otherwise it returns at once.

Settings (bicep sets only the first group; the rest are NOT yet in main.bicep)
  Set by bicep: AzureWebJobsStorage__*, EnterpriseQueue__queueServiceUri/__credential/__clientId,
    ENTERPRISE_WORK_QUEUE_NAME.
  Required when enabled: EnterpriseStorage__tableServiceUri/__credential/__clientId,
    ENTERPRISE_JOBS_TABLE_NAME, EnterpriseSnapshots__blobServiceUri/__credential/__clientId,
    ENTERPRISE_SNAPSHOT_CONTAINER_NAME, EnterpriseCoordination__blobServiceUri/__credential/__clientId
    (optional ENTERPRISE_COORDINATION_CONTAINER, ENTERPRISE_COORDINATION_BLOB), ENTERPRISE_HEARTBEAT_INTERVAL_SECONDS,
    ENTERPRISE_HEARTBEAT_LEASE_SECONDS, ENTERPRISE_MAX_EXTERNAL_WRITE_SECONDS (optional ENTERPRISE_CLOCK_SKEW_SECONDS),
    APRYSE_LICENSE_KEY and the AI key variable named in sharepoint-settings.json.
  Sweeper adds: ENTERPRISE_SWEEPER_RUN_ID (and needs no snapshot, Graph or AI settings).
  Credentials must be "managedidentity". No keys, SAS tokens or connection strings are read.

Build
  python build_deployment.py <new-directory> [--settings <sharepoint-settings.json>]
  Copies only the imported modules. --settings writes sharepoint-settings.json with auth forced to
  managed_identity (rejects any key containing "secret"). Without it the worker fails closed.

Tests (fictional data, no network)
  python -B -m unittest discover -p "test_*.py"
