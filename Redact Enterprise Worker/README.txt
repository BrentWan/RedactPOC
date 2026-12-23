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


ENTERPRISE LAUNCHER (timer "enterprise_launcher", every minute)
----------------------------------------------------------------
Starts Enterprise runs the way the POC starts its own: set the SharePoint
"Redaction Initiation" item to Start Test = Yes, Processing Mode = Enterprise
(optional Batch Size). DISABLED unless ENTERPRISE_LAUNCHER_ENABLED is exactly
"true". The POC timer still blocks Enterprise; only the launcher opts in
(InitiationControl.claim(allow_enterprise=True)). Retry Uncertain and Reset stay POC-only.

Flow: claim (item -> In Process) -> freeze snapshot -> write enterprise run
marker (processing.lock metadata enterprise_run_id; the lease is retained by
design) -> each tick discovers up to ENTERPRISE_LAUNCHER_MAX_PAGES (default 1,
max 100) pages from the checkpoint, staging jobs and queueing work -> when
discovery completes the item is set back to No. An active marker blocks any new
claim. Documents are discovered always; mail only if
ENTERPRISE_LAUNCHER_EMAIL_ENABLED is exactly "true". Batch Size caps discovered items.
dynamic_destinations true and rule-selected libraries are refused.

Settings (managed identity only): EnterpriseLauncherStorage__tableServiceUri,
EnterpriseLauncherQueue__queueServiceUri, EnterpriseLauncherSnapshots__blobServiceUri,
EnterpriseLauncherCoordination__blobServiceUri (each with __credential=managedidentity
and __clientId), ENTERPRISE_JOBS_TABLE_NAME, ENTERPRISE_WORK_QUEUE_NAME,
ENTERPRISE_SNAPSHOT_CONTAINER_NAME, optional ENTERPRISE_COORDINATION_CONTAINER
(redactit-coordination) and ENTERPRISE_COORDINATION_BLOB (processing.lock).
Ship sharepoint-settings.json as for the worker.

Extra access the launcher needs (run it under its own identity if possible):
 - Table Data Contributor on enterprisejobs (add/update rows and checkpoints)
 - Queue Data Message Sender on enterprise-work
 - Blob Data Contributor on the snapshots container and on the coordination
   container (create container, write blob metadata, lease)
 - SharePoint Graph read on the site/library, plus write on the Redaction
   Initiation list item (claim/finish)
 - Mailbox read, only if mail discovery is enabled

Known gaps: existing working copies are not skipped at discovery (the worker
settles them as "existing"); a crash between claim and marker leaves the item In
Process for an operator to reconcile; the marker/lease persists until an
operator releases it and blocks POC batches meanwhile.
