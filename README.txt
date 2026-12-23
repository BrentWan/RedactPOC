Redact POC - local setup
========================

The source can be opened in any suitable editor. The .vscode folder is optional
editor configuration. The application requires Python and the dependencies in
Redact POC\requirements-poc.txt; Azure Functions uses the separate requirements
in Redact Function\requirements.txt.

For a new checkout, from the repository root in PowerShell:

  python -m venv .venv
  .\.venv\Scripts\python -m pip install -r "Redact POC\requirements-poc.txt"
  .\.venv\Scripts\python -m pip install -r "Redact Function\requirements.txt"
  if (!(Test-Path "Redact POC\.env")) { Copy-Item "Redact POC\.env.example" "Redact POC\.env" }
  if (!(Test-Path "Redact POC\sharepoint-settings.json")) { Copy-Item "Redact POC\sharepoint-settings.example.json" "Redact POC\sharepoint-settings.json" }

To generate the optional synthetic email fixtures, install the additional
dependencies in Redact POC\requirements-synthetic.txt.

Fill in the secrets in .env, and update the pointers in
sharepoint-settings.json when using a different environment. The template
contains the existing environment's non-secret settings, including site and
mailbox details, and should be treated as sensitive. The actual .env and
sharepoint-settings.json remain local and are excluded from Git.

For the optional folder reset tool, also set REDACT_FUNCTION_SUBSCRIPTION,
REDACT_FUNCTION_RESOURCE_GROUP and REDACT_FUNCTION_NAME in .env. These must
identify the Function app whose storage supplies the processing lock.

The example preserves current POC settings, including disabled label checks.
The Redaction Initiation list's Processing Mode choice selects Sequential
(one item at a time) or Parallel (up to four documents or emails together).
Sequential is the SharePoint column default. The control item must contain a
valid selection; a missing or invalid value blocks a test run.
The choice column may also contain Enterprise, but selecting it is blocked:
the separate enterprise processing path has not been implemented.
The updated Sequential and Parallel runners support Batch Size and Retry
Uncertain. A normal run selects at most Batch Size eligible documents and
emails combined; Sequential selects documents first and Parallel interleaves
the sources. Retry Uncertain = Yes independently requests eligible Uncertain
documents only; it ignores Batch Size and does not process new documents or
emails. Its single-choice field must contain Yes, No and In Process. The
claimed retry stays In Process across timer deferrals and returns to No after
the cohort finishes; an interruption may require reconciliation. A Blob cohort
and checkpoint preserve the selection across timer deferrals. The previous
Uncertain copy is retired only after the new outcome, source metadata and
audit history are verified; incomplete handoffs require reconciliation.
Normal document attempts write current notes without embedding prior attempts;
Uncertain retries retain previous attempts in source and audit notes, subject
to SharePoint column limits. Existing audit records are not rewritten.
The new paths have offline tests only: actual SharePoint and Azure
behavior, recovery, performance and costs remain unverified. The currently
deployed app may ignore these controls; use a controlled test after deployment
and do not treat the feature as production-validated.
enterprise_queue_simulation.py is a synthetic-only local SQLite prototype for
testing queue claims and recovery; it is not connected to processing, is not
included in deployment and must not be used with real documents or personal
data. It does not validate cloud concurrency, external writes, AI costs or
production throughput. Expired claims require reconciliation, not automatic retry.
enterprise_storage.py is an unconnected Azure Storage foundation for immutable
snapshots, queued job references and conditional job claims. It is not included
in the deployment package and does not yet run documents or emails. Its tests
use in-memory clients and an offline transport for the actual Azure Tables SDK,
not Azure or a storage emulator. The POC requirements include its Azure Queue
and Table SDKs for local development.
enterprise_admission.py is a separate, unconnected experiment for a run-level
worker registration gate. An admission conditionally updates the gate and
creates a worker record in one same-partition Table transaction; draining
conditionally closes the gate. Competing stale operations fail and uncertain
results require reconciliation. Gate changes require checks through the
existing local run coordinator before and after the operation. These checks
are not atomic with the Table write and do not authenticate the worker or
durably bind the gate to the run lease. A registration is not permission to
process: draining does not stop admitted workers, and records are not
automatically removed.
It cannot fence external writes or prove a run is safe to release. It is not
in the deployment package and must not be used with live data. Offline tests
use fictional in-memory clients and inspect SDK batch construction. Separate
opt-in Azurite Table tests exercise conditional admission and drain races,
duplicate transaction rollback and a simulated lost response after a real
emulator commit. Azurite Table is a preview emulator, not Azure; these tests
do not establish cloud concurrency, authentication, throughput or safe recovery.
An unconnected read-only helper lists up to one logical Table page of recorded
worker attempt IDs for investigation. It does not authenticate workers or
show whether they started, stopped or finished, and cannot authorize recovery.
The cursor and IDs require protection; observations can be incomplete or
stale, and the page limit does not bound retries, elapsed time or cost.
A separate unconnected point-read helper inspects one supplied worker attempt
after an uncertain admission. It reports a valid record as recorded and a
specific Table EntityNotFound response as not observed; missing tables,
ambiguous 404s, read failures and invalid records raise errors instead.
Neither result proves whether the write ultimately committed, a worker was
authenticated, started or stopped, or an external write completed. Do not use
either result to retry, authorize processing or release the run marker. This
observation may immediately become stale, contains an attempt ID that needs
protection, and does not limit SDK retries, elapsed time or costs. Azurite
returns an ambiguous ResourceNotFound for a missing worker record; the helper
therefore raises rather than reporting confirmed absence. Azure behavior
remains unverified.

To run the optional admission integration tests, start a dedicated Azurite
Table instance bound to 127.0.0.1 with an unused port, in-memory persistence
and telemetry disabled. Do not use a shared instance or real data. In another
PowerShell session, set AZURITE_TABLE_TEST_PORT to that port, then run from
Redact POC:

  python -B -m unittest -v test_enterprise_admission_azurite

The tests create and delete uniquely named fictional tables. They skip unless
the port is explicitly supplied and only connect to 127.0.0.1. Stop the
dedicated emulator afterward; its in-memory data is discarded.
enterprise_workload_policy.py is an unconnected claims-comparison experiment,
not authentication or a production authorization boundary. With explicitly
configured fictional values it rejects missing or mismatched tenant,
service-principal object ID, client application ID, audience, issuer and app
role, v1 tokens, delegated scopes and missing app-only idtyp. It compares
already-authenticated v2 API access-token claims; it does not accept or validate tokens,
signatures, expiration or request headers. Do not pass it untrusted claims
or use it for live admissions. The future trusted ingress must validate
the access-token signature, issuer, audience and lifetime, prevent bypass and header spoofing,
and reliably supply validated claims. Entra must be configured to emit the
optional idtyp claim and grant the chosen app role; actual claim mappings and
platform configuration remain unverified. A worker-attempt ID is not a
workload or process identity. Storage write permissions, coordinator
exclusivity and recovery still require design and independent validation.
Redact Coordinator is a separate, local Function App scaffold for future
Enterprise coordination. Its only admission route always returns HTTP 503 and
never processes a request; the temporary Function-key setting is not workload
authentication. It has no identity integration, admission-storage access,
worker control or recovery connected to the route. It is not deployed or ready
for live use.
Its build_deployment.py prepares a new directory containing only the
coordinator app, unconnected storage helper, host configuration and
requirements; it copies no current tenant settings or secrets. A future client deployment must separately
configure and validate authentication, managed identities, storage RBAC,
networking, monitoring and costs. The existing Function App and Sequential
and Parallel modes remain separate.
To prepare the nonfunctional local scaffold without deploying it, run:

  python "Redact Coordinator\build_deployment.py" "<new directory>"

The directory must not already exist. The scaffold has not been tested in a
Functions host or Azure; use a Python version supported by its requirements.
auth_settings_preview.py can generate an offline, partial authsettingsV2
properties preview from explicitly supplied tenant, coordinator application,
worker application and worker service-principal IDs for the selected Azure
cloud. It proposes Entra authentication, HTTPS, no excluded paths and both
worker application and principal allowlists. Run it with --help for inputs;
its output contains identity metadata and must be protected. It is not a full
deployment template, is not included in the app package and must not be
applied as-is. It has not been validated by Azure. API registration and token
version, app-only identity and role checks, claims mapping, trusted ingress,
storage permissions and authentication compatibility remain unverified; a
Function key is not workload identity. Admissions still always return 503.
For an offline comparison, pass the same identity arguments and --compare-file
with a local authsettingsV2 JSON object containing properties. The command
checks the preview fields, additional allowed-principal groups, other identity
providers and a platform config-file override. It outputs only mismatch paths,
returns nonzero on mismatch or invalid input, and does not print file contents.
The supplied file can contain sensitive configuration and must be protected.
A match covers only those fields: it does not fetch or verify Azure settings,
inspect application settings, proxy or network configuration, validate tokens,
claims mapping or RBAC, or establish that a request cannot bypass authentication.
It is not a release gate or evidence that the endpoint is safe.
Microsoft documents that App Service maps some claim names, including tid,
and that claims mapping requires the token store; actual claim availability and
mapping must be verified before connecting the workload policy:
https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-user-identities
https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-provider-aad#authorize-requests
coordinator_storage.py provides an unconnected Azure Table client using
ManagedIdentityCredential, without connection-string, shared-key or CLI
credential fallback. It requires the Azure cloud, account and table names and
an explicit identity selection: a canonical user-assigned client ID or None
for the platform's default identity. Actual identity selection depends on the
hosting environment and must be verified; the intended host is App Service.
It constructs standard HTTPS Table endpoints and cloud-specific token
audiences for global, US Government and China clouds; other endpoint types
are not supported. The helper owns and closes both client and credential.
Local tests use fictional credentials and a fake transport, not Azure.

This client does not restrict other writers. Before enabling admissions,
establish and test table-scoped coordinator RBAC, verify the worker has no
write access including inherited roles, and address account keys and SAS.
Shared Key may be enabled even when its setting is unset. Disabling it on the
existing account could break the existing Function's storage connection
string. The selected design direction is a separate Enterprise storage
account, not yet provisioned or costed; its access boundary still needs to
be designed and verified. No storage settings or roles have been changed.
Authentication, ingress, runtime identity and storage authorization remain
unverified in Azure.

storage_access_preview.py is an offline, non-deployable access-plan preview
for explicitly supplied subscription, resource group, separate account,
admission table and coordinator/worker principal object IDs. It rejects the
same supplied account or principal for both purposes, constructs the candidate
table scope, and lists controls that remain unverified. Run it with --help;
it requires the coordinator dependencies and its output contains sensitive
resource and identity metadata. It neither contacts Azure nor proves that the
supplied names or identities are correct. It is not in the built app package.
The candidate Storage Table Data Contributor role can delete the table as
well as its entities. The preview also lists a narrower, unverified custom-role
candidate with entity read, add and update data actions and no management or
delete actions. The current admission experiment reads and queries records,
inserts and conditionally updates them, including an atomic insert/update
transaction; Microsoft documents authorization for each transaction operation
separately. This candidate permits updates throughout the assigned table, not
just particular rows. It is not a role definition or an enforced deny, and
other assignments can grant additional access. Test it in an approved Azure
environment before relying on it, including successful admission operations,
denied coordinator entity/table deletion, and denied worker reads and writes.
Restrict and verify who may change role assignments or re-enable Shared Key.
For a separately approved isolated Azure test, use disposable identities and a
dedicated table with fictional data. Verify the actual runtime identities and
effective direct and inherited roles first, including groups and management
rights. As the coordinator, test reads, paged queries, inserts, ETag-conditional
updates, successful admission transactions and rollback on a conflicting
transaction. Confirm entity and table deletion are denied. As the worker,
confirm reads, inserts, updates and transactions against that table are denied.
Use a positive control for each identity and check authorization error details:
network failures, missing resources or RBAC propagation delays do not prove
permission denial. Separately verify Shared Key and SAS restrictions, role
assignment/role-definition administration, and who can change the account's
Shared Key setting. This is a verification plan, not an instruction to run it.
See Microsoft documentation for operation permissions, table scope and Shared Key:
https://learn.microsoft.com/en-us/rest/api/storageservices/authorize-with-azure-active-directory#permissions-for-table-service-operations
https://learn.microsoft.com/en-us/azure/storage/tables/assign-azure-role-data-access
https://learn.microsoft.com/en-us/azure/storage/common/shared-key-authorization-prevent

An unconnected staging helper accepts up to 1,000 supplied document or email
sources, validates the batch and verifies and restores the frozen rules and
reference-list snapshot before creating pending jobs without publishing messages.
It detects duplicates within that batch only;
replays can encounter jobs already staged. Partial writes and conflicts require
reconciliation, and its observed count does not prove discovery is complete
or authorize processing. It does not enumerate sources, save a discovery cursor,
enforce distributed coordination or replace existing mode prerequisites.
Its restartable pending-job scan can resend work after interrupted dispatch.
It may send duplicates and scans 256 table partitions each time; it does not
recover claimed jobs, prove discovery is complete, or indicate run completion.
Repeated scans and non-expiring messages need cost and cleanup controls.
An alternative, unconnected batch rescan accepts explicit per-call message
and partition limits and returns a continuation for the caller. It limits
queue sends, not all Table paging requests, execution time or total spending.
The continuation is not durable or tamper-protected and cannot prove a pass
or run is complete. Concurrently added jobs may be missed in one pass;
uncertain sends, interruptions and repeated passes may create duplicates.
A separate page rescan processes at most one logical Table page per call,
with a fixed page size of 1-1000 and a run-bound continuation. Empty pages
with continuations do not end a partition. It validates a whole page before
sending, but an uncertain send can still create duplicates on replay.
The page limit does not bound SDK retries, elapsed time, rows scanned or cost;
its cursor is neither durable nor tamper-protected. Concurrent discovery and
changes can still be missed. The existing batch and original unbounded scans
are unchanged and do not have this page limit. None is ready for live use.
An unconnected read-only inventory scan counts observed job states and
terminal jobs missing a processing status. It scans all 256 partitions,
returns no source identifiers, and fails on invalid or duplicate records or
an interrupted query. Counts can become stale or reflect concurrent changes;
even all-zero counts do not prove discovery or processing is complete and
must not authorize recovery. Queries read sensitive job metadata and require
appropriate access, cost controls and Azure validation.
An unconnected read-only investigation helper lists job IDs for one logical
Table page of claimed, held or reconciliation jobs. Its cursor binds the run,
state and page size; job IDs and cursors can be correlated with sensitive data
and must be protected. It is not a consistent snapshot or a complete list:
concurrent discovery and state changes can be missed. It does not show source
metadata, change jobs, authorize retry or acknowledgement, prove workers have
stopped, or permit marker release. A full pass requires at least 256 page
queries; retries, elapsed time and costs remain unbounded and unmeasured.
Azure paging and this helper have not been tested with live data.
enterprise_worker.py is an unconnected worker lifecycle tested with synthetic
handlers: it validates a queue message, checks a local coordinator's run lock,
claims a job, restores its verified frozen snapshot and records a completed or
held result. Local adapters in enterprise_processors.py connect it to the
existing document and email processors, but are not wired to a live runner.
A separate helper can acknowledge an already-received message after a local
coordination check, read-back of its completed or held job, and another
coordination and visibility check before queue deletion. A failure during
the terminal read or final check leaves the message unacknowledged for
reconciliation. Coordination can still be lost after the final check or
while deletion is in flight; this is not an atomic fence. The additional
check adds one coordination read per normally acknowledged job (500,000
more reads for 500,000 such jobs); latency and actual cost are unmeasured.
The storage finish operation rejects a supplied processing status that contradicts
the terminal outcome; older records without a status still require investigation.
An unconnected one-shot receiver requests at most one message and requires an explicit
visibility timeout. An empty queue does not mean the run has finished.
Offline tests exercise the Queue SDK through a fictional in-memory transport,
not an Azure queue or emulator. There is no automatic polling,
failed-acknowledgement recovery or distributed coordination. A failed or
unclaimed job needs reconciliation;
an unclaimed message must not be treated as proof of completion. Table claims
alone do not fence writes to SharePoint or the mailbox. Do not use this worker
with live data until coordination, adapters and recovery are implemented and
validated.
A separate, unconnected inspection helper can read the recorded state and
terminal processing status for a work message. For reconciliation jobs it
also reports the recorded prior state and reason, when available. Older records
may lack these details; missing values mean unknown. Invalid details raise an
error. This is a point-in-time observation, which may change immediately;
a missing terminal status is not proof of success. It does not check external
effects, retry, acknowledge or authorize any recovery action. It is not invoked
automatically by the receiver.
If snapshot reading or restoration fails, or a processor raises or returns an
invalid result, the worker checks coordination and attempts to move its
still-owned claim to reconciliation using a conditional update and readback.
It records a generic snapshot or processor failure reason, not the exception
details. The original error is still raised; if coordination or quarantine
fails, both errors are surfaced and the job may remain claimed or its update
may be uncertain. A quarantined job is not retried or acknowledged.
Quarantine does not prove that external operations have stopped or that a
retry is safe.
If processing and periodic renewal both fail, the worker surfaces both
errors as a group rather than replacing the processing error with the
renewal error. Error details may be sensitive.
The local worker uses an in-process receipt owner to serialize renewals with
acknowledgement. Periodic renewal is opt-in and requires an explicit interval
shorter than the visibility timeout. The renewal task is stopped and joined
before acknowledgement. A failed or uncertain renewal, coordination check or
acknowledgement invalidates that owner; if detected before the final checkpoint,
the worker leaves its claim for reconciliation. The caller must ensure one
owner per delivery and must not bypass it with the original receipt.
The one-message receiver tracks a conservative local visibility deadline from
before its receive request, checks it at worker checkpoints and before
acknowledgement, and rejects renewal responses that arrive too late. Periodic
renewal requires a tracked deadline. Direct helpers without receive timing
remain untracked and must not be used for live processing. These checks cannot
guarantee visibility or stop operations already in flight; timing, clock and
Azure service behaviour remain unverified. A blocked SDK call can delay
worker shutdown. There is no cross-process receipt coordination; renewal does
not make retry safe. This path is not connected to a live runner or Azure-tested.
The adapters still scan the audit list for individual items and have not
been shown to scale; do not treat them as ready for a large Enterprise run.
enterprise_audit_preflight.py is an unconnected, in-memory observation of
audit blockers in one enumeration. It retains the first blocker for each
source and the first global blocker, not successful entries. It does not
replace existing per-item checks or authorize processing or run completion:
the audit list may change during or after enumeration. Source and audit IDs
in the index require protection. Memory grows with distinct blocked sources.
Its in-memory summary reports issue observations by kind and distinct blocked
sources without including their identifiers. The same record can contribute to
both document and email counts, and repeated records are counted each time.
Summary counts can become stale and are not an audit or completion guarantee.
Synthetic tests do not establish SharePoint paging, throughput or costs.
enterprise_audit_delta.py is a separate in-memory experiment for applying
fictional delta pages. It checks page sequence and complete fields, rejects
repeated next links, keeps the last occurrence of a repeated item and stops on
deletion. It retains visited page links during each batch, so memory use grows
with page count. It commits the
observations only after a complete batch; an interrupted batch leaves the
previous observation, which may be stale. It makes no Graph requests, stores
no durable checkpoint and must not be used to authorize processing. Real
Graph field shapes, resynchronization, consistency and concurrent writers
have not been validated.
enterprise_audit_delta_reader.py is an unconnected read-only Graph paging
foundation. It restricts links to the configured audit-list delta endpoint,
disallows redirects and reports expired checkpoints for resynchronization.
It has not been tested against a live list and does not implement full
resynchronization, durable cloud checkpoints or authorization to process.
The existing Graph client's default redirect behavior is unchanged; the
no-redirect restriction applies only where explicitly requested.
enterprise_audit_delta_simulation.py is a separate synthetic-only local SQLite
experiment for atomically updating a fictional audit observation and its
checkpoint, with a revision check for competing local writers. An expired
checkpoint blocks the simulation until a complete synthetic rebuild; it
must restart from its originally supplied initial link and refuses to silently
omit a previously observed blocked record. The simulation cannot prove that
the supplied initial link is correct or tamper-free. It does not expose a
summary until the initial enumeration commits. Earlier simulation
schemas are refused without migrating their saved state; use a new fictional
database. It does not track previously successful records, so their
disappearance is not detected. It stores fictional source identifiers and
provides indexed, point-in-time observations of source-specific and global
blockers; these may be stale and do not replace the per-item audit checks or
authorize processing. Its database,
continuations and temporary journals are not protected for real data. Never
use real audit records, identifiers or Graph links with it. It is not a cloud
checkpoint implementation, a worker authorization mechanism or evidence of
production scalability or recovery.
The shared cloud lock has a local Enterprise run-marker foundation.
When used by updated code, an existing marker blocks a new timer batch or
reset, even if the lease has been broken; starting an Enterprise marker retains
the lock until a future, verified reconciliation method exists. This does not
authorize or fence distributed workers. The worker's current lock checks use
the in-process coordinator and do not provide cross-machine authorization or
prevent external side effects after a check. Older deployments and manual commands
that use only a local lock do not enforce this marker. Enterprise remains
disabled and these changes have not been deployed.
Enterprise audit references use a run ID and source-specific job ID. The
existing run_cost_summary.py only supports sequential and parallel timestamp
prefixes; Enterprise totals require a separate reconciled reporting method.
New Redaction Runs audit entries record the selected Processing Mode; manual
single-item command-line processing is recorded as Manual. Existing audit
entries are not changed. The audit list must contain a writable text column
named Processing Mode; older settings use that display name by default.
Parallel mode was confirmed in a small live test; this is not a production-scale
processing guarantee.
Selected read and AI requests retry explicit HTTP 429 throttling responses up
to twice. They respect server-requested delays up to 30 seconds; longer delays
fail rather than being shortened. Writes and ambiguous timeouts are not retried.
Exhaustion may stop the batch or leave an item uncertain or pending, requiring
an audit review and reconciliation.
For document assessments only, contradictory person-completeness diagnostics,
an unexpected medical-status uncertainty scope, and a missing listed primary
subject receive at most one extra AI attempt, and only after the previous
request's cost is recorded. This change is local and not live-verified. Costs include
both attempts; confidence is unavailable if an attempt is invalid. If the retry
also fails validation, the item remains Uncertain. Other model ambiguities are
not retried by this rule.
Do not run processing, reset or deployment until the target environment,
permissions and policy have been verified and the operation approved.

Client deployment is a design requirement, not yet a supported turnkey
handover. The Function deployment builder currently packages the local
SharePoint settings by default, including environment-specific site, mailbox
and AI details. To build a separate package using explicitly selected settings:

  python -B "Redact Function\build_deployment.py" "<new directory>" --settings "<target settings.json>"

VS Code staging still uses the local POC settings. Settings can contain
sensitive environment details; keep secrets outside them and review the
package before deployment. Never deploy the current environment's settings
to a client by default. Client-specific
identity, permissions, storage, AI, licensing, monitoring and recovery still
need to be configured and verified. Enterprise is not yet packaged or ready.
