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
enterprise_queue_simulation.py is a synthetic-only local SQLite prototype for
testing queue claims and recovery; it is not connected to processing, is not
included in deployment and must not be used with real documents or personal
data. It does not validate cloud concurrency, external writes, AI costs or
production throughput. Expired claims require reconciliation, not automatic retry.
enterprise_storage.py is an unconnected Azure Storage foundation for immutable
snapshots, queued job references and conditional job claims. It is not included
in the deployment package and does not yet run documents or emails. Its tests
use in-memory clients, not Azure or a storage emulator. The POC requirements
include its Azure Queue and Table SDKs for local development.
Its restartable pending-job scan can resend work after interrupted dispatch.
It may send duplicates and scans 256 table partitions each time; it does not
recover claimed jobs, prove discovery is complete, or indicate run completion.
Repeated scans and non-expiring messages need cost and cleanup controls.
enterprise_worker.py is an unconnected worker lifecycle tested with synthetic
handlers: it validates a queue message, checks a local coordinator's run lock,
claims a job, restores its verified frozen snapshot and records a completed or
held result. Local adapters in enterprise_processors.py connect it to the
existing document and email processors, but are not wired to a live runner.
A separate helper can acknowledge an already-received message after a local
coordination check and read-back of its completed or held job. An unconnected
one-shot receiver requests at most one message and requires an explicit
visibility timeout. An empty queue does not mean the run has finished. There
is no automatic polling, visibility renewal, failed-acknowledgement recovery
or distributed coordination. A failed or unclaimed job needs reconciliation;
an unclaimed message must not be treated as proof of completion. Table claims
alone do not fence writes to SharePoint or the mailbox. Do not use this worker
with live data until coordination, adapters and recovery are implemented and
validated.
A separate, unconnected inspection helper can read the recorded state and
terminal processing status for a work message. This is a point-in-time
observation, which may change immediately; a missing terminal status is not
proof of success. It does not check external effects, retry, acknowledge or
authorize any recovery action. It is not invoked automatically by the receiver.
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
fictional delta pages. It checks page sequence and complete fields, keeps the
last occurrence of a repeated item and stops on deletion. It commits the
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
refuses to silently omit a previously observed blocked record. It does not
track previously successful records, so their disappearance is not detected.
Its database,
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
For document assessments only, contradictory person-completeness diagnostics
and an unexpected medical-status uncertainty scope receive at most one extra AI
attempt, and only after the previous request's cost is recorded. Costs include
both attempts; confidence is unavailable if an attempt is invalid. If the retry
also fails validation, the item remains Uncertain. Other model ambiguities are
not retried by this rule.
Do not run processing, reset or deployment until the target environment,
permissions and policy have been verified and the operation approved.
