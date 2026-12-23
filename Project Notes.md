# Project Notes: Redact POC (Swanton data sharing)

> Keep this file current. Update it at the end of every working session (status, decisions, open items).
> Last updated: 23 Dec 2026 (end of day).
> **Never put secrets in here** (client secret, tokens, passwords). IDs are fine.

## RESUME HERE - state at end of 23 Dec 2026 (read this first)

**One-line status:** the Enterprise pilot is deployed in Azure (resource group
`rg-redact-enterprise-pilot`, UK South, dev subscription) and the worker code is
published, but EVERYTHING IS SWITCHED OFF. No Enterprise file has ever been
processed. The Redaction Initiation launcher is written and pushed to GitHub
(`9a0c493`, branch `enterprizeMethod_1`) but is NOT deployed.

### Switch state (checked in Azure at end of day)

| Item | State |
|---|---|
| Worker queue trigger `enterprise_work` on `func-redent-work-5yrpld` | OFF (`ENTERPRISE_WORKER_ENABLED=false`) |
| Sweeper timer `enterprise_sweeper` (same app) | OFF (`ENTERPRISE_SWEEPER_ENABLED=false`) |
| Launcher timer `enterprise_launcher` | NOT DEPLOYED (exists in code only; also off unless `ENTERPRISE_LAUNCHER_ENABLED` is "true") |
| Coordinator `func-redent-coord-5yrpld` | Published, `admissions` returns 503 (not wired); no timers |
| Enterprise in the POC Function (`RedactIT`, resource group `Demos`) | Blocked in code; Enterprise items are never claimed there |
| **Existing POC Function `RedactIT`** | **`REDACT_PROCESSING_ENABLED=true` (unchanged by us, left as found).** Its minute timer only acts when someone sets Start Test = Yes on Redaction Initiation. Set it to false if you want it fully quiet. |

Nothing in the Enterprise resource group can start work by itself. Before
re-enabling anything, make sure the Redaction Initiation item has Start Test = No.

### What is done
- Enterprise library, worker, sweeper, coordinator scaffold and launcher all built
  with local fictional-data tests (worker app 55, POC 1211 OK/40 skipped,
  Function 23, coordinator 64).
- Azure: resource group, two Flex apps, two storage accounts, jobs table, queue,
  containers, App Insights, managed identities and roles (Bicep deployments
  `redent-pilot-01` and `-02`).
- Worker published with dev SharePoint settings (managed identity,
  `dynamic_destinations` false). `APRYSE_LICENSE_KEY` and `AZURE_OPENAI_API_KEY` set
  on the worker app from the local `.env`.
- Worker identity `id-redent-work-5yrpld` has Graph `Sites.Selected` plus `write`
  on the CentralStorage site (granted via Graph Explorer, 201 Created).

### Decided
- Redaction Initiation (Start Test, Processing Mode, Batch Size) is the ONLY
  trigger, polled every minute, same as the POC. Sequential and Parallel stay in the
  POC Function and must not change. Enterprise is a third Processing Mode.
- New resource group; separate Enterprise storage; frozen rules/lists per run.
- Same dev site for now; client portability = swap the settings JSON per site.
- AI key from `.env` for now; managed identity is on the backlog.

### Next steps, in order
1. **Bicep for the launcher (review only first).** Add a launcher identity
   (recommended, separate from the worker) and roles: Table Data Contributor on
   `enterprisejobs`, Queue Data Message Sender on `enterprise-work`, Blob Data
   Contributor on `enterprise-snapshots` and `enterprise-coordination`; app settings
   `EnterpriseLauncher*` (Storage, Queue, Snapshots, Coordination, each with
   `__credential=managedidentity` and `__clientId`) as listed in
   `Redact Enterprise Worker\README.txt`. Run what-if, get approval, deploy.
2. **Graph for the launcher:** grant its identity `Sites.Selected` and site `write`
   (Graph needs write on the Initiation list item). Same method as the worker:
   `az rest` for the app role, Graph Explorer POST `/sites/{id}/permissions` for the
   site. Site ID: `f6gdcllf0r.sharepoint.com,133dcfc5-49b1-4c5c-8667-069dd7e8e640,e4a505be-6bf2-4ab0-afa8-fcaec5386489`.
   Graph Explorer needs delegated `Sites.FullControl.All` consented (it was).
3. **Add the Enterprise choice** to the Processing Mode column on the Redaction
   Initiation list (the code accepts an optional "Enterprise" choice).
4. **Publish** the worker with the launcher (rebuild with the worker-only settings
   copy: `Redact Enterprise Worker\build_deployment.py <dest> --settings <json>`,
   zip with `Compress-Archive -Path "$dir\*"`, deploy with
   `az functionapp deployment source config-zip -g rg-redact-enterprise-pilot -n func-redent-work-5yrpld --src <zip> --build-remote true`).
   The `--settings` file must have `dynamic_destinations` false and no secrets. Build
   output and zips go in `%TEMP%`, never into git.
5. **First test, 100 files from the 16 Dec data**, with the user watching: set
   `ENTERPRISE_WORKER_ENABLED=true` and `ENTERPRISE_LAUNCHER_ENABLED=true`, set
   `ENTERPRISE_SWEEPER_ENABLED` and its run id only when needed, then set the
   Initiation item (Enterprise, Batch Size 100, Start Test Yes). This is also the
   first real test of `apryse-sdk` on Flex Linux; if it fails, consider Premium.
   Afterwards switch all flags back to false.
6. Then phased batches 500, 1k, 5k-20k, 30k-100k, 200k-500k using the batch gate and
   cost report (needs the user's storage redundancy/hosting inputs and thresholds).

### Known gaps and risks to remember
- Launcher: existing working copies are not skipped at discovery (the worker settles
  them as "existing"); a crash between claim and marker leaves the Initiation item In
  Process and needs operator reconcile; the run lease stays held until an operator
  releases it, which blocks POC batches meanwhile.
- No reconciliation entry point, so quarantined jobs stay blocked.
- Verifier, readers and `cloud_lock` packaging for the worker not fully verified.
- Coordinator route not wired to the run registry or operator role; Easy Auth and
  alerts not set up; replay cache is per instance.
- Message visibility renewal on long items and clock skew are unmeasured; the
  `existing_copies` rebuild every 30 minutes is heavy at 500k files.
- No independent review of the Finding 1 fix.
- Costs are usage-billed and unmeasured; idle cost expected very small.
- Backlog: AI key to managed identity; Exchange RBAC only if mailbox processing is
  needed; remove Graph Explorer's delegated `Sites.FullControl.All` consent after
  use; dynamic destinations for multiple workers.

### Environment tips
- Python 3.15 only. Test deps in the session files folder (`deps`, `deps_func`,
  `deps_blob`); set `PYTHONPATH`, `PYTHONDONTWRITEBYTECODE=1`, run
  `python -B -m unittest discover -p "test_*.py"` in each app folder.
- Azure CLI is signed in as `brent@f6gdcllf0r.onmicrosoft.com`, subscription
  `661109cf-f64c-476a-92b6-b66a70762b91`, tenant `af39d455-bfe2-4a3e-9bd5-267e0a12cfaf`.
- Secrets (`Redact POC\.env`: client secret, AI key, Apryse key) must never be printed
  or committed. Make no cloud change, commit or push without explicit approval.

---

## Start here tomorrow - 23 Dec 2026

**Priority: resume and complete Enterprise processing.** Today we temporarily
paused Enterprise to test batches and investigate Uncertain cases. The
Enterprise foundations below are substantial but remain local, unconnected
and unsafe for live workloads. The separate coordinator's admission endpoint
still returns 503; Enterprise is not ready to run or deploy.

### Decisions and checks - 23 Dec 2026 (afternoon)

- **Decision:** the Enterprise pilot goes in a NEW resource group in the dev
  tenant (UK South), separate from the existing POC resources. Nothing has been
  created; deployment still needs explicit approval.
- **Flex checks (Microsoft Learn / Azure samples):** Python 3.12 is supported on
  Flex Consumption; instance sizes 512/2048/4096 MB; max 1,000 instances;
  `maximumInstanceCount` range 40-1000 (sample comment, not reference page).
  Still unconfirmed: `apryse-sdk` (private index) on Flex Linux, and whether the
  existing app is Linux or Windows.
- **Bicep:** CLI v0.50.24 installed locally; `main.bicep` compiles with no
  errors or warnings. `main.dev.bicepparam` is a placeholder and only compiles
  once a real 3-10 character `namePrefix` is supplied.
- **DEPLOYED (approved by user), 23 Dec 2026:** resource group
  `rg-redact-enterprise-pilot` (UK South, dev subscription), prefix `redent`.
  Deployments `redent-pilot-01` (base) and `redent-pilot-02` (jobs table,
  snapshot + coordination containers, worker roles/settings). Resources: Flex
  Consumption Linux apps `func-redent-coord-5yrpld` and `func-redent-work-5yrpld`
  (Python 3.12, 4096 MB worker, max 40 instances), storage `redentent5yrpld`
  (admission + jobs tables, work queue, work/snapshots/coordination containers)
  and `redenthost5yrpld` (host/packages), Log Analytics (1 GB/day cap), App
  Insights, two managed identities, custom no-delete table role. No code is
  published yet. Worker and sweeper are DISABLED (`ENTERPRISE_*_ENABLED=false`).
  Costs: usage-billed, idle cost expected very small, not measured.
- **New local app `Redact Enterprise Worker\`:** queue-trigger worker + timer
  sweeper wrapping the Enterprise library; fail-closed; 26 tests pass.
  Coordination marker is read-only blob metadata in the new Enterprise storage
  (design decision: keep separate from POC storage).
- **Worker code published, 23 Dec 2026 (afternoon):** zip built from
  `Redact Enterprise Worker\build_deployment.py` (46 files, no SharePoint settings,
  so it fails closed) and deployed to `func-redent-work-5yrpld` with remote build
  (`config-zip --build-remote true`); both `enterprise_work` and
  `enterprise_sweeper` registered. Apryse index `pypi.apryse.com` is open (no
  build key). `APRYSE_LICENSE_KEY` set on the worker app from the local `.env`
  (value never recorded). Worker/sweeper still DISABLED. Apryse runtime import on
  Flex Linux not yet exercised (needs a processing run). Coordinator not
  published; AI key, SharePoint settings and sweeper run id not set.
- **Published + permissions, 23 Dec 2026 (evening):** worker re-published with
  the dev `sharepoint-settings.json` (managed_identity auth, no secrets); coordinator
  published (`admissions` registered, still 503). `AZURE_OPENAI_API_KEY` set on the
  worker from local `.env` (value not recorded). Worker identity
  `id-redent-work-5yrpld` granted Graph `Sites.Selected` (app role, via az rest) and
  `write` on the CentralStorage site (via Graph Explorer, 201 Created).
  Portability: one SharePoint settings JSON per client (tenant, site, list/library
  URLs); swap it per deployment.
- **Backlog:** move the AI key to managed identity (OpenAI RBAC role); Exchange
  RBAC for the mailbox only when mailbox processing is enabled; remove Graph
  Explorer's delegated `Sites.FullControl.All` consent after use.
- **Resolved (user chose option A):** worker re-published with a worker-only
  settings copy where `dynamic_destinations` is false (POC settings file
  unchanged). Worker is still DISABLED.
- **Launcher built locally, NOT deployed (23 Dec):** user confirmed Redaction
  Initiation is the trigger, polled every minute like the POC. New timer
  `enterprise_launcher` in `Redact Enterprise Worker\` (off unless
  `ENTERPRISE_LAUNCHER_ENABLED` is "true"). `initiation_control.py` gained an
  opt-in `allow_enterprise`; the POC timer still blocks Enterprise. Each tick
  claims the item, freezes the snapshot, sets the run marker and discovers a
  bounded page count, then resets the item to No. Sequential and Parallel
  unchanged (POC 1211 OK/40 skipped, worker 55, function 23, coordinator 64).
  Still needed before use: launcher identity, roles (jobs table contributor,
  queue sender, blob contributor on snapshots and coordination, Graph read and
  Initiation write) and `EnterpriseLauncher*` settings in Bicep (see worker
  README); real SharePoint test. Gaps: existing working copies not skipped at
  discovery; a crash between claim and marker needs operator reconcile; the
  run lease blocks POC batches until an operator releases it.
- **Not yet done:** publish code to both apps (needs the Apryse index key at
  build time; first real test of `apryse-sdk` on Flex Linux); set
  `APRYSE_LICENSE_KEY`, AI key and sweeper run id (post-deploy, no secrets in
  files); Sites.Selected grant for the NEW worker identity
  (`44707e35-cf3c-4059-b6e4-3cfbd6e188c4`) plus Exchange RBAC; Easy Auth and
  alerts; reconciliation entry point; cloud_lock/verifier/readers not packaged;
  dynamic destinations refused; Enterprise still blocked in Redact Initiation.

### Enterprise: immediate next work

1. **Resume the coordinator security boundary.** Review the existing separate
   coordinator scaffold, admission transaction, identity policy and access
   previews. Select and implement the next locally testable slice of trusted
   worker authentication and coordinator-only admission, using established
   identity validation rather than trusting request headers or worker IDs.
   Keep admission disabled until the actual ingress, identity and storage
   boundary are independently validated.
2. **Make worker recovery safe.** Design and implement reconciliation of
   interrupted, duplicate or uncertain claims, renewals, acknowledgements
   and in-flight SharePoint/mailbox writes. A lease check, empty queue or
   missing record alone does not prove a worker has stopped or a retry is safe.
   Do not clear the Enterprise marker without verified reconciliation.
3. **Finish the distributed run lifecycle.** Connect durable discovery and
   dispatch, protected audit indexing and resynchronization, completion
   verification, monitoring, retention and cost reporting. The current staging,
   worker adapters and audit-index simulations are foundations, not a
   complete or scalable end-to-end runner.
4. **Validate in stages.** Continue with fictional data and local tests;
   extend emulator/integration coverage, then seek separate approval for an
   isolated Azure pilot with disposable data and verified identity, RBAC and
   recovery. Progress to measured representative batches only when safe.
   The provisional 500,000-file/72-hour goal and any runtime estimates remain
   unproven; calculate actual AI, storage, hosting, monitoring and retry costs.
5. **Prepare client portability.** Make environment configuration, identities,
   permissions, SharePoint/mailbox setup, licensing, monitoring and recovery
   repeatable without carrying our environment's settings or secrets into a
   client deployment. Client rollout is not yet a turnkey capability.

**Decisions to retain:** keep Sequential and Parallel selectable alongside
Enterprise; use a separate coordinator Function App and a separate Enterprise
storage account without changing the existing Function storage by default;
freeze rules and reference lists at Enterprise run start so changes apply to
the next run. Do not deploy, provision, alter cloud settings, process live
data, commit or push without separate approval.

**Where development stopped:** the local admission gate has conditional Table
transactions and seven fictional-data Azurite tests. A candidate narrow
Table role, managed-identity client and authentication comparison are
unconnected previews, not an enforced security boundary. The worker now
rechecks coordination before acknowledgement, but that is not an atomic
fence. The latest Enterprise/existing-mode selection passed 311 offline tests,
with 54 worker tests and 21 coordinator tests in separate runs. Tests and
temporary session dependencies do not prove Azure behavior.

### Enterprise progress - 23 Dec 2026 (local only, uncommitted)

Four parallel local workstreams, fictional data only; nothing deployed,
provisioned or connected to Azure. `Redact POC` suite: 1,012 tests OK
(7 skipped). `enterprise_deploy`: 8 OK. Coordinator: `test_coordinator.py`
needs `azure-functions`, which is not installed here, so it was not run in
full; the worker-identity tests passed in the worker's own run.

- **Coordinator auth:** `Redact Coordinator\worker_identity.py` validates
  signed Entra-style tokens (RS256 via injected key set, issuer, audience,
  tenant, expiry, application token only, appid+oid allowlist). Admission
  stays disabled: 503 unless `ADMISSION_AUTHENTICATION` is set, 401 on bad
  tokens, still 503 when valid. Open: JWKS retrieval/caching, settings loader,
  mapping identity into admission, replay protection, independent validation.
- **Worker recovery:** fence numbers on claim, durable write intent before
  external writes, `reconciliation` state that blocks retry/ack until
  `ReconciliationEvidence` is supplied, `verify_marker_release`. Open: real
  destination verifier, stale-claim sweeper, wiring into marker clearing,
  Azurite/Azure validation.
- **Run lifecycle:** new `enterprise_discovery`, `enterprise_completion`,
  `enterprise_monitoring`, `enterprise_cost_model` (no built-in prices;
  UNPROVEN ranges). Not wired to storage, worker or audit index.
- **Client portability:** `Redact POC\enterprise_deploy\` has a config
  template and fail-closed validator, an unvalidated setup runbook and an
  unapproved isolated pilot proposal. Roles/licensing are unverified.
- Python 3.12 is not installed; tests ran on 3.15 with temporary Azure
  packages in the session folder.

### Enterprise progress - 23 Dec 2026, round 2 (local only)

Suites: Redact POC 1,071 OK (27 skipped, mostly Azurite-gated), Coordinator
45 OK, enterprise_deploy 8 OK, Function 23 OK. Python 3.15, temporary
packages in the session folder. Nothing deployed or connected to Azure.

- **Coordinator:** added `signing_keys.py` (pinned https key endpoint, TTL
  cache, rate-limited refresh), `admission_settings.py`, `replay_guard.py`,
  `admission_identity.py`; identity reaches `EnterpriseAdmission` only via
  `authorize_validated_claims` / `admit_authorized`. Route still disabled.
  Open: modules not packaged/wired, no real HTTP fetcher, per-instance replay
  cache, no live Entra validation or independent security review.
- **Recovery:** `enterprise_verifier.py` (absent/complete/indeterminate from
  injected readers), `enterprise_sweeper.py`, `finish_failure` quarantine,
  `release_enterprise_marker`. Open: real SharePoint/mailbox/audit readers
  and lease probe; `cloud_lock.py` does not call the new release path.
- **Lifecycle:** `enterprise_lifecycle_adapters.py` and
  `enterprise_run_coordinator.py` connect discovery, completion, monitoring
  and audit sync to storage; end-to-end fictional simulation passes.
  Open: storage lacks change timestamp, checkpoint/ledger API and job
  listing (per-job reads will not scale to 500k); cost model not wired in.
  Five lifecycle files were converted CRLF to LF.
- **Azurite:** 20 integration tests passed against local Azurite 3.38 (run
  via the VS Code extension; gated by `AZURITE_TABLE_TEST_PORT`). Blob
  snapshots still faked. Emulator only; no Azure RBAC/throttling proof.
- **Docs:** runbook and pilot proposal checked against Microsoft Learn on
  23 Dec (Sites.Selected roles, Exchange RBAC for Applications, custom table
  role needed to withhold delete, etc.). Still needs a disposable-tenant test;
  licensing and prices unverified. 500k/72h is ~1.9 files/s average.
- **Needs the user:** pilot approval, tenant/region, real prices, measured
  batches, independent security review.

### Enterprise progress - 23 Dec 2026, round 3 (local only)

Suites: Redact POC 1,137 OK (40 skipped, Azurite-gated), Coordinator 61 OK,
enterprise_deploy 8 OK, Function 23 OK. Nothing deployed or cloud-connected.

- **Coordinator:** `jwks_fetcher.py` (stdlib https, allow-listed host, TLS
  verify, size cap, same-host redirects); route builds auth from valid
  `ADMISSION_AUTHENTICATION` settings only, goes through
  `authenticate_admission_request` (replay + logging), invalid/replayed 401,
  valid token still 503 (admission storage not connected). Package now
  includes all identity modules. Open: live Entra/TLS validation, shared
  replay store, pin `cryptography`, Entra tokens usually carry `uti` not `jti`,
  no identity-to-run binding (any permitted worker can admit into any run id).
- **Readers/marker:** `enterprise_readers.py` (read-only audit/SharePoint/
  mailbox, exhaustive paging), `enterprise_lease_probe.py`, verifier aligned
  to the real audit schema (`Outcome`), `cloud_lock.release_enterprise` is the
  only marker-clear path. Open: heartbeat/visibility writer, indexed Main
  Server ID column, live Graph validation.
- **Storage/lifecycle:** `changed_at` timestamps, paged job listing, checkpoint
  and ledger APIs, bucketed streaming `verify()`; 50k-job test under 15 MB.
  Open: discovery holds all ids in memory, several full-table passes,
  not tested on Azure.
- **Security review (Finding 1, medium) fixed:** `enterprise_write_guard.py`
  re-checks token+fence before every external write; sweeper records a
  quiet period; "absent" counts only after the quiet period and a current
  holder-stopped probe. Residual: check-to-write gap only bounded by
  `quiet_seconds`, non-atomic audit create, clock skew unmodelled.
  Finding 2 (replay not invoked by route) fixed by the route change above.
- **Cost:** `enterprise_cost_report.py` (actual vs modelled, user-supplied
  price table, no built-in prices) and `pilot_plan` (refuses extrapolation
  on <3 batches or <1,000 files). Not wired into lifecycle.
- **Azurite blob:** 13 snapshot tests passed on Azurite 3.38; emulator only,
  digest held in table rows so needs immutable storage/trust anchor in prod.
- **Still needs the user:** pilot approval, tenant/region, real prices,
  measured batches, run-binding decision, independent review of the fix.

### Enterprise progress - 23 Dec 2026, round 4 (local only, uncommitted)

Suites: Redact POC 1,207 OK (40 skipped), Coordinator 64 OK, enterprise_deploy
14 OK, Function 23 OK. Deployment plan from user: existing dev tenant, UK South,
separate resources; phased batches (P1 100/500/1,000; P2 5k/10k/20k; P3
30k-100k by 10k; P4 200k-500k by 100k); first data = 16 Dec run data in this
environment, later real client data; Uncertain reviewed via existing Uncertain
folder + Retry Uncertain; rules/lists freeze per run. Deployment approval
still pending: not sure yet; templates are review-only.

- **Heartbeat/scale/audit:** `enterprise_heartbeat.py` (fence-checked
  heartbeats, self-fence, `HeartbeatConfig` interval rules), lease probe fed
  from stored evidence, bounded-memory discovery (50k test), single-pass
  `verify()`, `enterprise_audit_create.py` (no adoption of definite conflicts).
  Residual: skew unmeasured, post-check stalls bounded only by quiet period,
  SharePoint unique-value atomicity unproven, "interrupted" needs a queue reader.
- **Run binding:** operator role separate from worker role; `create_run`
  writes cap + immutable assignments; `admit_authorized` only for assigned
  workers into open runs; `jti`/`uti` configurable; `cryptography>=46,<52`.
  Route still 503 and not wired to registry/operator role.
- **IaC draft (not compiled, not deployed):** `enterprise_deploy\infra\`
  (main.bicep, main.dev.bicepparam, DEPLOY-REVIEW.md). Open: native packages
  (`apryse-sdk`, `lxml`, `Pillow`) on Flex Linux, Python 3.12 support on Flex,
  min instance count, custom table role DataActions, manual Graph/Exchange/
  OpenAI/Easy Auth/alerts steps; app settings are placeholders.
- **Prices:** `price_table.template.json` + `price_notes.md` (public list
  UK South, USD, retrieved 23 Dec; GPT-4o 2024-11-20 $3.025/$12.10 per 1M
  in/out). Storage blend and per-worker-hour hosting rate deliberately null;
  EA/contract rates, redundancy (LRS assumed), Tables account type unresolved.
- **Rollout tooling:** `phased_rollout_plan.md`, `enterprise_batch_gate.py`
  (GO/HOLD/STOP, fail closed), `enterprise_uncertain_report.py` (ids and
  reason codes only). Thresholds are proposed defaults; reason codes are
  keyword-matched; not wired to storage/audit/cost.
- **Still needs the user:** deployment approval, storage redundancy and
  hosting size, thresholds, confirm Flex vs Premium, Graph/Exchange/OpenAI
  grants, independent review, manual deploy per DEPLOY-REVIEW.md.

### Current POC and handover cautions

- The user's screenshot showed audit 930 as Success after a retry; its
  person-recheck note confirms the prior context-review code path ran. It is
  not proof that all content was correctly assessed.
- A further unsupported-alias fix is **local and packaged**, not confirmed
  deployed or live-tested. The latest package is
  `Redact Function\deploy-alias-recheck-20261222.zip`; VS Code staging was
  refreshed. It passed 307 Python 3.12 processing/Function tests and seven
  builder tests. Check with the user and verify current deployment/run state
  before any deployment or retry; do not assume the timer or controls are idle.
- In Sequential/Parallel, normal batches cap documents and emails together.
  Retry Uncertain selects all eligible uncertain documents, ignores Batch Size
  and excludes email. Its live handoff and recovery still require controlled
  validation; don't trigger it expecting a single-file retry.
- Branch: `enterprizeMethod_1`; the worktree has extensive uncommitted and
  untracked work. Preserve it. This notes file is now eligible for Git
  tracking but is not backed up by Git until committed and pushed. Review
  its environment-specific information before sharing it.

Detailed history follows; [README.txt](README.txt) documents the local
Enterprise components and their limitations.

## Uncertain primary-subject diagnostic - 22 Dec 2026

The user supplied a screenshot of a PDF retry with a current-attempt
`Model primary subject is missing for a listed person` error and a different
earlier person-match recheck error in the retained history. In local source,
the exact message is raised when `subject_status` is `listed_person` but
`primary_subject` is null. It indicates inconsistent assessment fields, not
proof that a name is missing from a reference list or that the file is about
the current staff identified in a separate assessment. The underlying PDF,
model response, run-time lists and deployed version were not independently
inspected, so the cause of the inconsistent assessment is not established.
The medical uncertainty diagnostics in the screenshot are additional
unresolved findings, not proof of a medical record or an identified subject.
At the time of investigation the local safeguard held the file as Uncertain;
this validation error was not included in its focused person-match or bounded
validation retry. No processing, document, deployed code or cloud setting was
changed during the investigation.

Read-only follow-up: source item 79 is a two-page image-only service-group
report. Visual inspection found several separate service-user incidents,
generic staff/service-user references and named recipients/signatory; four
recipients matched the current staff list, while the other recipient and
signatory had no exact match in the four current person lists. No exact former
person name or specifically identified listed medical subject was observed.
An unnamed service user or a staff recipient alone does not establish a
listed-person medical association. Whether the content is medical and whether
there is any less-obvious identifying evidence still require proper assessment.

Audit 883 at 15:09 UTC recorded Success with no former-person or medical rule
match; audit 913 at 16:01 was Uncertain after a person recheck; audit 928 at
16:08 was Uncertain due to the inconsistent primary-subject fields. SharePoint
source versions 26.0 and 28.0 were byte-for-byte identical to the current
source, so the document content was unchanged across those version points.
No current row in the rules or four person lists has a modification timestamp
after audit 883; this does not prove a historical snapshot or rule deletions.
The deployed code/model versions and original model responses were not
independently verified. The PDF has no selectable text, although its pages
are visually readable; the local PDF redaction path requires searchable text
when names actually need redaction. Source reads and local rendering did not
call the model, rerun processing or change SharePoint. Temporary page renders
were removed. Cloud read transactions may have negligible normal cost.

The user clarified that a medical hold requires a specific connection to a
listed current or former resident or staff member, subject to genuine
unresolved evidence. Local rule evaluation can continue when medical status
is undetermined but the association is established as not associated.
In audit 928 the inconsistent primary-subject response stops PDF assessment
before the later medical-identity recheck and rule evaluation, so the hold is
not proof that a medical association was found. The earlier audit's diagnostic
included `SU` as an unresolved person-rule candidate; the local generic-role
recognizer includes `service user` but not `SU`. The abbreviation's meaning
must be established from context, since it can also be someone's initials.
This is a possible contributor to that earlier hold, not a proven explanation
of the model response. No code change or new model call was made.

The user further clarified that an `SU` reference which cannot be explicitly
associated with someone on the configured lists should not itself cause a
hold; apply the other rules normally. This is a routing requirement, not proof
that the current implementation already handles this case correctly.

The user clarified that this principle applies to any unidentified person,
including references such as `SU`, `TU` and `the user`. The AI should assess
the medical subject in context rather than treating a reference or a recipient
as proof of a link. The application already used AI for the initial PDF and
medical assessments; the observed inconsistent response prevented the latter
recheck from being reached.

Local source now permits one bounded document-assessment retry for a missing
listed primary subject, with both attempts' usage included in audit costs.
It clarifies the existing AI instructions for unidentified people and records
a note when incomplete person matching is resolved by the existing contextual
recheck. Medical rechecks recognize `the user` as a generic reference, without
overriding an exact listed name. Specific unresolved links, unreadable content,
other rules and existing image-safety checks remain in force. AI results are
not guaranteed; repeated invalid or genuinely unresolved findings remain held.
The medical recheck reports the association and, when supported, evidence.
Extra retries can increase AI cost; amounts depend on the document and model.

Local regression suites passed 287 tests on Python 3.15; a subsequent targeted
61-test run also passed. After discovering a Python 3.12 interpreter and
installing dependencies in the session directory, 303 processing and Function
tests also passed on the target runtime. This fix has not been deployed or
verified against the live PDF; no live retry or new model call was made.

At the user's request, built `Redact Function\deploy-context-review-20261222.zip`
and refreshed `Redact Function\deploy-vscode` for the usual Azure-pane deploy.
The 41-file archive passed integrity and snapshot/staging comparisons and uses
managed identity. Settings contain environment-specific details and must be
protected. No deployment or processing was initiated; check the active run,
timer and pending controls before an approved deployment. The isolated test
dependencies are not part of this package.

Read-only check of audit 929: the active VS Code deployment succeeded at
17:33:46 UTC on 22 December. Application Insights records the corresponding
timer invocation starting at 17:33:40 UTC, before deployment completed; audit
929 was created at 17:34:16. The run therefore overlapped deployment, so its
timestamp alone does not establish which code was loaded. The deployment
record does not identify a package hash, and attempts to read deployed source
for comparison returned HTTP 404. The VS Code staging directory was verified
against the prepared package before deployment, but the live files could not
be independently compared.

Audit 929's current attempt is Uncertain during AI PDF person matching, not
the missing-primary error seen in audit 928. It records a `possible_alias` for
a former staff list entry, but the model supplied no document mention. The
current code does not perform the generic incomplete-person recheck when a
specific possible reference person is supplied. This is not proof of a real
identity or medical association, and the audit alone does not establish
whether there is supporting contextual evidence. The AI existing-person
assessment also contained a separate contradictory/ambiguous staff entry.
No processing, retry, deployment, control or cloud setting was changed.

The user subsequently supplied a screenshot showing audit 930 as Success for
the same source after a retry. Its current-attempt note includes the new
person-matching recheck wording, which is present in the new package and absent
from the previous retry-trigger package. This establishes that this particular
new-code path ran, but not that every outcome or extracted passage is correct.
The model's medical recheck reported nonmedical content for that attempt.

At the user's request, local source now permits a bounded independent person
recheck when the model alleges a possible alias for a named list entry but
provides no corresponding document mention. The recheck must explicitly
resolve each such entry against the original document and confirm complete,
readable assessment; an unresolved or malformed response remains Uncertain.
Specific identified possible links, exact matches and other medical/image
safeguards remain in force. Rechecks incur extra model cost. Offline validation
passed 307 Python 3.12 processing/Function tests and seven deployment-builder
tests. Built `Redact Function\deploy-alias-recheck-20261222.zip` and refreshed
the Azure-pane staging directory; all 41 files were compared and archive
integrity and managed-identity settings verified. This additional fix is not
deployed or live-verified.

## Phased brief timing revision - 22 Dec 2026

Created v2 Word and PDF briefs. The phase table now separates indicative
chargeable active person-days from unattended automated run hours and shows
individual run times and totals for each phase. The user specified one active
working day for the 100/500/1,000-run stage and requested an allowance for our
team's review. Refinement is allowed at 1-2 working days per phase boundary;
automated waiting is not charged. The four boundaries include readiness after
initial implementation.

The Enterprise runtime scenarios extrapolate the existing unvalidated
7-21-day, 500,000-file model under continuous operation; they are not measured
performance. Each listed batch is assumed to be a separate run, including
30k/100k and 200k/500k; startup, pauses, review, retries and approvals are
additional. Enterprise remains unavailable and the effort to finish and
validate it is not included in the 5-7-day client setup allowance.

The 100/500/1,000 stage has 1,600 file-runs to review. An explicitly
unmeasured illustration of 2-5 minutes per item and an 8-hour day gives
6.7-16.7 additional person-days of team review; calibrate against real
representative cases. Later sample and held-file review is also chargeable,
with scope and actual rates not yet known. The brief retains estimated AI
cost and notes that platform, storage, licences and reruns are unquantified.
Both v2 files were checked for their timing content, seven-page pagination and
the retained diagrams. No deployment, live process or Azure resource changed.

## Phased stakeholder brief - 22 Dec 2026

Created new Word and PDF briefs alongside the unchanged 16 Dec originals.
The proposal allows 5-7 working days for initial POC setup in the client / LC
environment, followed by gated 100/500/1,000 and 5,000/10,000/20,000 runs,
then larger-volume stages. It allows 1-2 working days between phases for
review and refinement, extending where necessary. Processing, detailed review,
approval, additional fixes and production hardening are extra; an overall
18-20 day finish has not been established.

The brief compares illustrative 2-4x Parallel throughput with an unvalidated
Enterprise model. Its Parallel scenario extrapolates the 16 Dec sequential
audit-window rate; the later eight-item Parallel run is not a throughput
benchmark. For 500,000 files the illustrative automated first-pass scenarios
are about 39-78 days for Parallel versus 7-21 days for Enterprise at the
stated model assumptions, running continuously. Neither is a measured
forecast. The 72-hour Enterprise target would require about 6,944 files/hour
and 6.7-13.3 million available SharePoint RU/day at the model's assumed
40-80 RU/file, exceeding the modelled tenant app budgets. Enterprise remains
blocked and unproven; neither implementation nor safe large-scale recovery
is included in the initial setup allowance.

The historical 16 Dec AI token estimate and the 50-case safety findings remain
in the brief. Actual Parallel and Enterprise compute, storage, transactions,
monitoring, review, retry and licensing costs are not measured; the token
extrapolation is not a bill. The PDF was exported locally from Word and
checked for seven-page pagination, phase/timing content and both diagrams.
No live processing, deployment, Azure resource or control was changed.

## Batch size and Uncertain retry discussion - 22 Dec 2026

The user reported that a 12-item batch appeared to run after requesting an
Uncertain retry. Its actual live processing state and outcomes have not been
independently established by this change. The user approved making Retry
Uncertain a standalone trigger, and replacing old Main Server notes on normal
attempts while preserving attempt history for Uncertain retries. The local
implementation claims Retry Uncertain as In Process, keeps that status across
durable timer continuations, and sets it to No on completion; both processing
modes use the same retry-only cohort and exclude email. Normal document audits
no longer copy previous attempts, and existing audits are not rewritten.
The old deployment rejects an extra Retry Uncertain choice; the new deployment
requires In Process for retries and accepts the old two-choice schema for normal
runs. Do not deploy or change the schema during active or unreconciled work.
With the new code, a pending Retry Uncertain Yes can start automatically once
the choice is available. The changes and retry handoff still need controlled
live verification. No cloud controls, live data or deployed code were changed.
Retrying incurs AI and cloud/SharePoint processing costs, not yet quantified.
The deployment snapshot is `Redact Function\deploy-retry-trigger-20261222.zip`;
its 41 root files were checked against the build folder and current sources,
with archive integrity and managed identity verified. The full POC suite
passed 960 tests (7 skipped) before the final invalid-control safeguard; 200
focused tests passed after it. The Function/package suite passed 23 tests.
No live retry or deployment was performed.

After the user deployed and requested reset, the 14:45:53 UTC invocation
acquired the lock and failed during initiation-control validation, before the
reset phase. A read-only local check found Processing Mode choices `Sequential`,
`Parallel`, `Enterpise` (misspelled); Retry Uncertain choices are `Yes`, `No`,
`Choice 3` (extra). The control currently reads Start Test `No`, Reset `Yes`,
Processing Mode `Parallel`, Batch Size `20`, Retry Uncertain `No`. The
coordination blob is infinitely leased; subsequent timer invocations fail at
lock acquisition. The app's processing switch is `true`. Existing reset audit
boundary metadata is present, but does not prove whether other previous work
completed. No lease was broken, controls edited, reset run or Azure settings
changed during this read-only investigation. Azure telemetry and read requests
may incur negligible normal charges. Schema correction, stopping repeated
invocations and safe recovery need agreement and reconciliation.
The user corrected `Enterpise` to `Enterprise`; a subsequent read confirmed
that Processing Mode validation now passes. `Choice 3` remains in Retry
Uncertain and would block a test request; the reset request remains Yes.
With the user's approval, `REDACT_PROCESSING_ENABLED` was set to `false` and
independently read back. The original invocation log shows lock acquisition,
initiation-control phase and failure, but no reset-phase entry. The lock
remains leased and requires a separately approved release after confirming no
other processing is active; the pending reset must not restart accidentally.
The user confirmed no other process was active and approved releasing the
retained lock only. With processing still disabled, the infinite lease was
broken conditionally and read back as unlocked; coordination metadata was
unchanged. No reset or file/audit change was performed. Reset remains requested
and requires separate approval before processing is re-enabled.
The user separately approved the reset and its working-copy deletion scope.
Processing was re-enabled, the reset began at 15:00 UTC and the Function log
reported completion at 15:02:22. Readback showed Reset and Start Test both No;
the user also confirmed the reset was fine. Pending or failed audit items still
require reconciliation. Processing remains enabled. The user removed the
extra Retry Uncertain choice; read-only validation now accepts both test
controls, with Batch Size 8 and Retry Uncertain No. Start Test and Reset are
both No. This live reset incurs normal Azure and Microsoft 365 transaction
costs; the amounts were not measured.
The user then initiated a Parallel normal batch with Batch Size 8 and Retry
Uncertain No. The Function log reported completion at 15:06:30 UTC and Start
Test returned to No. A read-only count of audit entries created since the run
started found exactly eight: six documents and two emails, with seven Success
and one To Be Checked. This confirms the small live batch count, not the
accuracy or shareability of any individual output, retry safety or large-scale
performance. AI and Azure charges for the run have not been quantified.

The user encountered VS Code's "No azure function project root could be found"
message before deployment. The workspace contains several Function projects;
the installed Functions extension's silent root detection does not select one
when multiple projects are found. Set `azureFunctions.projectSubpath` to
`Redact Function`, which contains `host.json`; deployment still targets
`Redact Function\deploy-vscode` and its pre-deploy build task. This local
configuration fix has not yet been confirmed by the user retrying deployment.
No deployment, Azure resource or live data was changed; no Azure costs arose.

The user wants a selectable batch size for new work, counting documents and
emails together. They also chose an option to retry all eligible Uncertain
documents: when selected, the run is document-retry-only, processes no new
files or emails, and ignores the batch-size limit. For example, 1,500 eligible
Uncertain cases would all be included even if the batch size were 1,000.
The requested controls are now implemented locally for Sequential and Parallel
and included in a test package; they have not been live-verified.

The user reports adding `Batch Size` (Number) and `Retry Uncertain` (Yes/No
Choice) to Redaction Initiation. This has not been independently checked.
The previously deployed code has not been verified to understand these fields;
do not assume that merely adding them limits a live run or enables retry.
Local control validation recognizes the fields and permits normal capped
batches or Uncertain document retries. Reset remains separate. Enterprise
remains unavailable.

The retry design must safely reconcile original sources, working copies and
audit history, and avoid an automatic repeat loop when an outcome remains
Uncertain. A verified successful retry must update the Main Server source from
No to Yes and record the new processing notes and date; review, stop, failed
or still-Uncertain outcomes must not be reported as successful. The old
Uncertain outcome must remain in the audit history. The user wants Main Server
and audit notes to retain each attempt, with the newest retry notes above prior
attempts. Do not silently truncate or overwrite earlier notes; handle column
limits and concurrent updates safely. The user chose to retire the previous
Uncertain working copy after its replacement outcome has been verified, while
retaining attempt notes in the audit. No copies have been changed by this
decision. Sequential normal batches select documents first; Parallel normal
batches interleave documents and emails. Interrupted handoffs require manual
reconciliation. The deployed app's compatibility with the Enterprise choice
remains unverified. No Azure resources or live data were changed; future
processing costs are unmeasured. Enterprise scaling work is paused for this
discussion, not abandoned.

Local document source notes now prepend a run reference, outcome and timestamp
while retaining previous notes. New document audit entries retain earlier
attempt notes and outcomes, newest first. Version and readback checks reject
unverified updates; configured length limits fail rather than truncate. The
source change adds one item read and one schema read per recorded outcome;
the existing audit guard scans the audit list per document, which may be
expensive at scale. Live column behavior and charges are unverified.

Local retry discovery matches Uncertain working-copy correlations to Main
Server `No` sources and their latest Uncertain audit. Its runner is enabled
in the test package but has not been deployed. An in-memory test identified
50,000 synthetic candidates; it does not measure SharePoint scan time,
throughput, safety of replacement, or Azure costs.

Normal capped batches now store an immutable cohort in a separate Blob and
checkpoint progress, including Sequential and Parallel deferral. Offline tests
cover 50,000 mixed identities, interruption safeguards and selected SDK request
conditions; they do not prove Azure behavior, privacy, retention or recovery.
Full discovery may exceed the 15-minute starting budget.

Retry-only cohorts and a guarded handoff are now enabled in the local runner.
The handoff checks source and audit history and versions, creates
a replacement in a run-specific folder when the result remains Uncertain,
and conditionally retires the previous copy after verification. Failures require
reconciliation; empty temporary folders may remain. Mock tests cover successful
and repeated-Uncertain outcomes, changed copies, pending outcomes, history loss,
move failure, both modes and continuation without repeating an attempt. They do
not validate actual SharePoint copy/move/delete or ETag semantics, concurrent
human edits, cloud interruption or an end-to-end live handoff. Controlled
testing with disposable files is needed before relying on the behavior.

The latest selection passed 421 offline processing, retry, coordination and
Enterprise tests, plus 23 Function/package/trigger tests. Integration tests
exercise actual audit updates and routing against fictional in-memory Graph
responses, and an actual control/Blob-checkpoint flow against fakes. A fresh
test package was created at `Redact Function\deploy-batch-retry-20261222.zip`
and verified against its generated directory; it contains sensitive
site/mailbox settings but no .env file. No deployment, Azure resource or live
data was changed, and there were no Azure charges from this offline work.
Keep the timer disabled until the target and control item are checked; start
with a small, approved disposable-data test. Added Graph and Blob requests,
audit scans, temporary folders, storage retention, throughput and future
charges are unmeasured; the audit guard scans the audit list per document and
may be prohibitively expensive at scale.

## Worker acknowledgement checkpoint - 22 Dec 2026

The unconnected worker now rechecks coordination after reading back a terminal
job and then checks its visibility deadline again before queue deletion.
Previously coordination could be lost during that read and the worker would
still attempt acknowledgement. Tests reproduce that failure and visibility
expiry during the added coordination check. The verified terminal job remains
recorded and the message remains unacknowledged for reconciliation.

This reduces one race window; it does not atomically fence queue deletion,
prevent in-flight external writes, establish cross-process authorization or
make recovery safe. Enterprise remains blocked. The added check costs one
additional coordination read per normally acknowledged job: approximately
500,000 extra reads for 500,000 such jobs, before retries. The one-message
path now makes roughly six Blob-property coordination checks per normal job;
actual latency, throughput and charges are unmeasured. No Azure resource or
live data was changed and the offline work incurred no Azure charges.
The 54 worker tests and 311-test Enterprise/existing-mode selection passed
with fictional data and the existing session-only SDK dependencies.

## Coordinator authentication comparison - 22 Dec 2026

The offline authentication preview now optionally compares selected properties
in a local authsettingsV2 JSON file. It reports mismatch paths without printing
input values and rejects duplicate JSON keys, invalid input and oversized
files. It detects changes to preview fields, extra allowed-principal groups,
other enabled or uncertain providers and a platform config-file override.
Microsoft documents allowed applications AND allowed principals, but OR
between principal checks, so extra groups can broaden access.

This is not Azure readback or a security approval: matching fields do not verify
other app settings, networking, effective RBAC, token authentication or claim
mapping. App Service can map claim names (including tid), and Microsoft says
claims mapping requires its token store. The actual mappings and claim
availability need verification before integrating the unconnected policy.
The endpoint remains disabled; no resources, settings or live data were
changed. Twenty-one coordinator tests and six workload-policy tests passed
under Python 3.15 with existing session-only coordinator dependencies.
There are no Azure costs for these offline changes.
Reference:
https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-user-identities
https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-provider-aad#authorize-requests

## Coordinator Table permissions - 22 Dec 2026

The offline access preview now lists an unverified custom-role candidate for
the current admission experiment: entity read, add and update data actions,
without management or delete actions. Microsoft documents separate
authorization of each entity-group transaction operation. This is not a
deployable role definition, an enforced deny, or proof of effective access:
updates cover the assigned table, and other grants can add permissions.
README.txt describes a future approved isolated Azure verification, including
positive controls, transaction rollback, worker denial and management/Shared
Key/SAS checks. The existing contributor-role comparison remains available.

Local validation passed 17 coordinator and 309 targeted POC tests under Python
3.15 using pre-existing session-only dependencies. No emulator or Azure access
was used for this change; no resources, roles, settings or live data were
changed. Admissions remain disabled. Local work incurred no Azure charges;
future resource and operation costs remain unmeasured.
References:
https://learn.microsoft.com/en-us/rest/api/storageservices/authorize-with-azure-active-directory#permissions-for-table-service-operations
https://learn.microsoft.com/en-us/azure/storage/tables/assign-azure-role-data-access

## End-of-day handover - 21 Dec 2026

Enterprise scaling remains in local development and is not ready for live
processing. Sequential and Parallel modes must remain available, and eventual
deployment to a client's environment remains a design requirement.
The chosen direction is a separate coordinator Function App and a separate
Enterprise storage account, without changing the existing Function storage.

The coordinator admission route still returns 503. Its managed-identity
Table client, authentication preview and storage-access preview are
unconnected; none proves a trusted identity or an exclusive write boundary.
The most recent coordinator selection passed 16 tests under Python 3.12.
Earlier, a separate combined selection passed 322 tests, including seven
local Azurite Table tests; those results do not prove Azure behavior or scale.
The target of 500,000 items in 72 hours remains unproven.

On resumption, investigate a narrower coordinator Table role and the
permissions needed for admission transactions, then plan verification of
coordinator access, worker denial, inherited access, management permissions
and Shared Key/SAS protections. Continue with trusted ingress and worker
authorization, safe shutdown and recovery around in-flight external writes,
discovery, durable audit and completion, scaling and cost controls, and
client portability. Keep the route disabled until the security boundary and
recovery are independently validated. Actual Azure provisioning, setting
changes, deployment and live processing require separate approval.

No Azure resources were changed by the latest offline work. Future hosting,
storage, transactions, networking and monitoring costs are not yet measured.
The worktree contains substantial uncommitted changes and untracked source;
preserve them. At that time this notes file was ignored by Git and was not
backed up by a normal commit; see the current handover above. Test dependencies
installed under session-state are temporary.

## Enterprise storage access preview - offline only

The separate-account direction now has a local, non-deployable access-plan
preview. It accepts explicit subscription, resource group, Enterprise and
existing Function storage names, admission table name and coordinator and
worker principal object IDs. It rejects matching supplied accounts or
principals and malformed resource names, and displays a candidate coordinator
role at the specific admission-table scope. This is input validation only:
it cannot establish that the real accounts or principals are different.
It requires coordinator dependencies, produces sensitive resource and identity
metadata, does not contact Azure and is excluded from the app package.

Microsoft documents table-scoped Storage Table Data Contributor, but that
role includes table deletion as well as entity access. It is a candidate,
not an approved least-privilege solution; a narrower custom role and the
required transactional operations need evaluation and Azure testing.
The preview calls for Shared Key to be explicitly disabled only on the new
Enterprise account, verification of all direct and inherited access (including
worker denial), key and SAS paths, and restrictions on changing roles or
re-enabling Shared Key. Administrative privileges, alternative identities and
configuration changes can otherwise bypass the proposed boundary.

No Azure configuration was inspected or changed, no live testing was
performed and no resources were provisioned. The admission endpoint still
returns 503. Offline previewing incurs no Azure charge; hosting, storage,
transactions, network and monitoring costs are still unmeasured.
All 16 coordinator tests passed under Python 3.12; Pylance found no syntax
errors in the changed Python files.
Microsoft references:
https://learn.microsoft.com/en-us/azure/storage/tables/assign-azure-role-data-access
https://learn.microsoft.com/en-us/azure/role-based-access-control/built-in-roles/storage#storage-table-data-contributor
https://learn.microsoft.com/en-us/azure/storage/common/shared-key-authorization-prevent

## Coordinator managed-identity storage client - unconnected

The separate coordinator package now includes an unconnected Table-client
helper using ManagedIdentityCredential and azure-data-tables 12.7 or later.
Inputs explicitly select cloud, standard storage account and table names,
and either a user-assigned identity client ID or None for the platform default.
Standard HTTPS endpoints and token audiences are constructed for global,
US Government and China clouds. Other endpoint types are not supported.
The host environment ultimately controls credential selection; the intended
App Service identity and its permissions must be verified in Azure. The helper
uses no connection-string, shared-key or CLI credential fallback; identity and
authorization failures propagate. It closes the client and credential.

Offline SDK pipeline tests use a fictional token and fake transport, proving
request endpoint, audience, authorization header, failure propagation and
cleanup only. They do not prove token issuance, RBAC, real service behavior,
the chosen identity or an exclusive write boundary. The admission endpoint
remains unconnected and returns 503. Azure SDK dependencies were installed
only in session-local test storage; no Azure resources or roles were changed.
All 13 coordinator tests passed under Python 3.12. Pylance found no syntax
errors; its editor environment still reports `reportMissingImports` for
`azure.data.tables`.

Table-scoped Storage Table Data Contributor is a possible coordinator role,
but inherited permissions, account keys, Shared Key and SAS must also be
addressed and verified for both worker and other principals. Shared Key
being unset does not mean disabled. The existing Function currently uses an
AzureWebJobsStorage connection string, so disabling Shared Key on its account
could break current behavior. The user selected a separate Enterprise storage
account as the design direction instead of migrating the existing account.
This is not approval to provision or change Azure resources; isolation,
permissions and Shared Key/SAS controls still require design and verification.
Client hosting, storage, transactions, networking and monitoring costs remain
unmeasured.

## Admission transaction tests - local Azurite Table

Seven new opt-in integration tests exercised the unconnected admission gate
against a dedicated Azurite 3.38.0 Table service, using its in-memory store,
loopback-only listener and disabled telemetry. They covered normal registration
and draining, concurrent admission versus draining, both forced stale-gate
orderings, duplicate-transaction rollback and a simulated lost response after
the emulator committed. Coordination was mocked; no worker authentication,
actual external writes or distributed end-to-end processing was tested.
Tables had unique fictional names, were deleted after each test, and the
dedicated emulator was stopped. No cloud requests or Azure charges occurred.

For a missing entity, Azurite returned HTTP 404 `ResourceNotFound` rather than
the more specific `EntityNotFound`. The existing helper correctly raises on
this ambiguous result; it was not weakened to claim absence. A real Azure
response has not been verified. Azurite Table support is a preview and cannot
prove real Azure transactions, throughput, retries, identity enforcement,
failover, safe recovery or costs. These results supersede earlier notes saying
no emulator had been exercised, but only for the admission operations above.

The combined regression selection passed 322 tests, including the seven
Azurite tests. The emulator tests skip unless an explicit local port is
provided and were verified to skip by default. Pylance found no syntax errors
but the editor still reports `reportMissingImports` for `azure.data.tables`.

## Coordinator authentication settings preview - offline only

The separate coordinator now has an unconnected authsettingsV2 properties
preview generator. It requires an explicit supported cloud, tenant ID, API
application ID, worker application ID and worker service-principal object ID;
it rejects invalid, missing, zero and shared API/worker application IDs. It
proposes Entra-only authentication, HTTPS, no excluded paths, a tenant-specific
issuer and API audience, and both application and principal allowlists.
Microsoft documents those two configured allowlists as combined with AND.
The generator is not included in the Function package, makes no cloud calls,
and does not provision, apply or verify settings. Its output contains tenant
and identity metadata and must be protected.

The preview is not a full deployment template and must not be applied as-is.
The API registration, single-tenant restriction, v2 tokens, optional app-only
`idtyp`, app role, actual platform claims mapping, ingress and spoofing
protection, storage RBAC, provider credential requirements and behavior in
each client environment remain to be established and independently tested.
The current Function-key scaffold still returns 503; neither the preview nor
Function keys implement workload authorization or prevent in-flight writes.
No live identity, endpoint or Azure resource changed, and local previewing
incurs no Azure cost. Eventual hosting, storage and monitoring costs are
unmeasured.
Eight local coordinator tests passed under Python 3.12; Pylance reported no
syntax errors or preview-module diagnostics. These tests check generated
properties and fail-closed behavior, not Azure authentication.

References: https://learn.microsoft.com/en-us/azure/templates/microsoft.web/sites/config-authsettingsv2
and https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-provider-aad .

## Separate coordinator scaffold - local only

The user selected a separate coordinator Function App for local Enterprise
development. A minimal independent Function App now exposes one admission
route that always returns HTTP 503 and performs no processing. It deliberately
does not parse identity headers, grant admission, access storage or start a
worker. The temporary Function-key setting is not workload authentication.
The existing Function App and its routes were not modified.

At that stage the separate package builder wrote only the coordinator Function
source, host.json and requirements.txt into a new directory; it now also
includes the unconnected storage helper. It does not copy local settings or
secrets, and refuses an existing destination. The root ignore
rules now explicitly permit coordinator source while retaining the existing
credential exclusions and the pre-existing `.fake` entry. The app is not
connected or deployed. Enterprise remains blocked; identity ingress and
authorization, coordinator-only storage RBAC, per-client configuration,
safe shutdown and fencing external writes remain to be implemented and
validated. This local work creates no Azure resources or costs; eventual
hosting and storage charges depend on the plan and workload and are unmeasured.
Three coordinator tests and two existing Function route tests passed locally
with Python 3.12 and the Azure Functions SDK 1.26.0; the built coordinator
package was also imported in a separate process. Pylance found no syntax
errors, though the editor reports `reportMissingImports` for
`azure.functions`. A Functions host and Azure have not been tested.

## Coordinator hosting considerations

The trusted coordinator still needs a real authenticated boundary. The current
Function App exposes Function-key HTTP routes and runs the existing timer.
App Service authentication applies across incoming HTTP requests, although
specific paths can be excluded. Enabling or excluding paths without a tested
route-isolation design could affect existing callers or expose the coordinator.
Functions in one app share the app's execution context and settings, so
worker code must not be able to use coordinator-only storage credentials.

The selected separate coordinator Function App with its own identity and
authentication gives a clearer boundary than an isolated route in the
current app, but increases
deployment and operational complexity; worker isolation, storage RBAC and
the end-to-end authentication behavior still require verification either way.
Client deployment needs reproducible, environment-specific configuration.
Costs depend on the plan, executions and other resources and are not yet
estimated; a separate app does not by itself establish a particular cost.
No deployment or cloud change has been made.

References: https://learn.microsoft.com/en-us/azure/app-service/overview-authentication-authorization
and https://learn.microsoft.com/en-us/azure/azure-functions/functions-how-to-use-azure-function-app-settings .

## Uncertain worker admission - point observation

The unconnected Enterprise admission experiment can now inspect one supplied
worker-attempt record with a Table point read. A valid matching, versioned
record yields `recorded`; only HTTP 404 with the Table `EntityNotFound` code
yields `not_observed`. Missing tables, ambiguous errors, read failures and
invalid records raise rather than being treated as absence. Offline tests
exercise the actual Azure Tables SDK with fictional HTTP responses, including
different 404 codes and a conflicting status. The observation is read-only
and may immediately become stale; it does not prove a write ultimately
committed, a worker identity or lifecycle state, or that external writes have
stopped. It does not permit retry, processing or releasing the marker.
Attempt IDs and observation data need protection.

Existing Function HTTP routes use Function keys. App Service built-in
authentication applies to all incoming HTTP calls unless configured
otherwise, so changing it without an isolation and compatibility design may
disrupt existing routes. No authentication setting, endpoint, Function
package or cloud resource was changed. A trusted coordinator boundary,
storage write restrictions, operational recovery and fencing external writes
remain open. One point read reduces investigation scope but Azure retries,
latency and transaction charges remain unmeasured; the local tests make no
cloud calls and incur no cloud transaction costs. The combined offline
regression selection passed 315 tests; Pylance found no syntax errors but
still reports `reportMissingImports` for the editor's `azure.data.tables`.

## Enterprise workload identity policy - local experiment

The selected trusted-coordinator approach has a new unconnected policy
experiment, not a working identity boundary. With explicit configuration it
compares fictional, already-authenticated Microsoft Entra v2 claims for the
tenant, worker service-principal object ID, client application ID, API
audience, issuer and required app role. It rejects delegated scopes, missing
or non-app `idtyp`, missing claims and mismatches. Attempt IDs remain tracking
identifiers, not individual process identities.

No token or request-header parser, authentication middleware, endpoint, live
admission integration, storage access restriction or infrastructure was added.
The experiment cannot validate signatures, token lifetime or trusted ingress.
Before any integration, use an established platform/library to validate API
access tokens, prevent ingress bypass and header spoofing, verify claim mappings and
isolation in the target tenant, configure the optional `idtyp` claim and app
role, and restrict admission storage writes to the trusted coordinator.
Do not treat passing the policy or unit tests as authentication, safe
recovery, worker termination or fencing external writes.

Microsoft guidance: https://learn.microsoft.com/en-us/entra/identity-platform/claims-validation
and https://learn.microsoft.com/en-us/entra/identity-platform/access-token-claims-reference .
Configuration must be supplied separately for each client environment; issuer
is explicit rather than tied to one cloud. Costs for the eventual ingress,
identity, monitoring and storage are unmeasured; the local experiment creates
no cloud resources and makes no cloud calls. Enterprise remains blocked and
existing Sequential and Parallel behavior is unchanged. The combined local
offline regression selection passed 312 tests, including six workload-policy
tests; Pylance reported no syntax errors or policy-module diagnostics. The
tests do not establish that the real identity boundary works.

## Client portability requirement - 21 Dec 2026

The Enterprise scale-out must remain compatible with the existing setup and
retain Sequential and Parallel, while making a future deployment into a
client environment as seamless as practicable. The user confirmed the POC
should work first on our own site and tenant; a client deployment is contingent
on their adoption. This is a release requirement, not a claim that client
deployment or Enterprise processing is ready.

The Function package builder now accepts an explicitly selected target settings
file for a separate package, without changing the existing default or VS Code
staging. It replaces the authentication section with managed identity.
The default remains the local SharePoint settings file, including its
environment-specific site, mailbox and AI details.
The example settings also contain details of the current environment and
must not be treated as a generic client template. The Function currently
uses AzureWebJobsStorage as a connection string for its shared lock and
diagnostics. Enterprise Queue, Table, snapshot and worker foundations are
not yet connected or packaged. There is no verified repeatable
client-environment provisioning or migration process.

The client-ready design must separate deployable application code from
environment-specific configuration and secrets; provide a safe, repeatable
configuration and deployment process; and explicitly cover SharePoint lists
and columns, mailbox, identity and permissions, storage, AI deployment and
pricing, Apryse licensing, network controls, monitoring, recovery, retention
and handover. Never include current-environment identifiers or secrets by
default in a client package. Validate missing or mismatched configuration
before enabling processing. Test installation and isolation with fictional
data in a second environment, including both existing modes and Enterprise
when ready. Do not copy active queues, leases, snapshots or audit state
between environments without a separately designed and approved migration
and reconciliation procedure.

Hosting ownership, client tenant/subscription boundaries, deployment and
permission responsibilities, and client-specific policy remain to be agreed.
Managed identity is used by the current Function for Graph; its permissions
and availability in each client environment must be verified, not assumed.
Resource SKUs, subscription quotas, licensing and actual transaction costs
remain unmeasured and must be confirmed for each deployment. Seven Function
packaging tests passed locally, including explicit fictional settings, missing
settings without fallback and the existing VS Code staging behaviour. This
change incurs no cloud cost. No cloud resources, data or running application
were changed.

## Monday handover - 21 Dec 2026

**Resume point:** Enterprise worker recovery. The local one-message worker
now tracks a conservative visibility deadline and supports opt-in periodic
renewal using the in-process receipt owner. Processor failures can now be
conditionally quarantined for reconciliation. Combined processing and
renewal failures are now reported together. A read-only inventory scan can
observe job-state counts without declaring completion. A bounded, resumable
pending-job rescan is available locally but is not scheduled or durable. A
separate page-limited rescan and a read-only page-limited investigation
listing have now been added for local testing. An unconnected bounded staging
helper can record supplied discovery items without publishing work.
An unconnected admission-gate experiment now tests registration versus
draining, but is not a worker authorization system. Cross-process
authorization, operator recovery and fencing external writes remain
unimplemented. Continue recovery and lifecycle design; the Enterprise
development section records limitations.

**Working state:** branch `enterprizeMethod_1`; previous Enterprise foundations
were committed in `97e1b4e`. New worker renewal and deployment portability
changes are uncommitted. The root `.gitignore` has a separate local modification;
preserve it. At that time this notes file was ignored by Git; see the current
handover above for its status. Do not assume it is backed up or upload it
without review and approval. No Enterprise changes have been deployed.

**Safety:** Enterprise remains explicitly blocked. Continue development and
testing locally with fictional data; do not deploy, provision cloud services,
process live data, commit or push without separate approval. Never clear or
break the Enterprise marker as a substitute for reconciling workers and
external side effects. Older deployments and manual commands may not enforce
the marker. The deployed code may reject all processing modes while the
Enterprise choice exists; do not start a live run until compatibility is
deployed and verified.

**Next work:**
1. Recheck the working tree and the local tests. Continue designing distributed
   worker authorization and safe reconciliation of in-flight external writes
   before treating retries or stale claims as safe.
2. Address visibility renewal, duplicate deliveries, uncertain receives and
   acknowledgements, and operator recovery without inferring completion from
   an empty queue, an unclaimed message or a single state observation.
3. Implement and validate protected durable audit-index synchronization,
   initial enumeration and full resynchronization, while preserving the
   existing per-item audit safety checks. The present Graph reader and SQLite
   experiments are unconnected; SQLite simulations are for fictional data only.
4. Complete discovery/dispatch, reliable run completion, retention and
   Enterprise cost reporting; extend emulator testing beyond admission and
   seek approval for a staged pilot. Distributed end-to-end validation has
   not yet been established.

The 500,000-item/72-hour target is provisional, with 24 hours a stretch;
neither throughput nor real costs have been measured. At that time, normal acknowledgement
implied roughly five Blob-property coordination checks, one Queue
receive, one Queue delete and an additional Table verification read per job,
before other operations, empty polls and retries; see the 22 Dec checkpoint
above for the current count. Inspection adds one Table
read only when called.

**Most recent validation:** 306 targeted POC tests passed on 21 Dec using
session-only SDK dependencies and fictional data. Another 21 Function
packaging/trigger tests passed; endpoint tests were previously run separately
under Python 3.12, not as one fully provisioned combined Function suite.
Pylance still reports missing `azure.data.tables` and `azure.storage.queue`
imports in the editor environment; verify the selected environment before
release. To repeat the POC test selection while the session dependency
folder still exists, run in PowerShell:

```powershell
$env:PYTHONPATH = 'C:\Users\brent.pearson\.copilot\session-state\c153c915-03ff-4a8b-86b3-a4a69f3d697b\files\azure-storage-deps'
Set-Location 'C:\ProCode\Leonard Cheshire\Redact POC'
python -m unittest test_enterprise_admission test_enterprise_worker test_enterprise_storage test_enterprise_processors test_connected_sources test_enterprise_queue_simulation test_enterprise_audit_delta_simulation test_enterprise_audit_delta_reader test_enterprise_audit_delta test_enterprise_audit_preflight test_audit_log test_batch_runner test_initiation_control test_cloud_lock
```

The session folder may not persist; if absent, use a properly provisioned local
environment with the documented POC requirements instead. Do not copy real data
or credentials into test fixtures or notes.

## Enterprise development - 18 Dec 2026

Worker identity design, 21 Dec: the user selected the trusted coordinator
approach for local development. The present Function uses managed identity
for Graph, a storage connection string for the shared lock, and Function-key
HTTP endpoints. None establishes an individual worker process identity for
the unconnected admission experiment. A worker UUID is an attempt identifier,
not authentication. A possible next design is a trusted coordinator that
validates the worker workload identity and controls admission writes, with a
separate identifier per attempt. Workload identity alone would not prove
individual process identity or fence in-flight external operations. Hosting,
access controls, identity separation, failure handling, portability and costs
must be decided and validated before production implementation or deployment. No cloud
resources, data or running application were changed.

Worker attempt investigation, 21 Dec: a read-only helper in the unconnected
admission experiment lists one logical Table page of recorded worker attempt
IDs. It validates records, version metadata, ordering and the run-bound page
cursor; an empty page can still have a continuation. Fictional tests include
the real Tables SDK with an offline transport, invalid records, repeated
pages and no-write observations. The expanded offline selection passed 306
tests. This is not the selected coordinator's identity verification: a record
may be from an uncertain admission and does not prove a worker's identity,
activity or termination. It cannot authorize retry, processing or marker
release. Observations may be stale or incomplete; IDs and cursors need
protection. One page means one logical Table query, not bounded retries,
latency or cost. Actual Azure behavior and charges are unmeasured; no cloud
operations, deployment, live data or AI costs occurred.

Admission coordinator checks, 21 Dec: the unconnected gate experiment now
requires a local coordinator object and calls its existing Enterprise run
verification around gate creation, admission and draining. Fictional tests
exercise the actual CloudRunLock logic with mocked Blob operations, including
an inactive lock and mismatched marker. A failed check before a write stops
the operation; a failed check after a write reports an uncertain outcome and
leaves any resulting record for reconciliation. The test selection passed
302 offline tests. The editor still reports a missing Azure Tables import.

These are cooperative, point-in-time checks, not an atomic link between the
Blob lease and Table transaction. The gate can remain open or a worker record
can exist after a failed post-write check. An arbitrary supplied coordinator or
worker ID is not a verified identity, and the gate cannot prevent bypass or
fence external operations. Do not use the experiment for authorization,
processing, retry, or marker release. Successful gate creation adds two local
coordinator checks, while admission and draining each add three; when using
CloudRunLock, these checks request Blob properties. Actual retries, charges,
scalability, identity controls and Azure behavior remain unverified. No cloud
operations, deployment, live data or AI costs occurred.

Worker admission gate experiment, 21 Dec: an unconnected Azure Table adapter
experiments with an open/draining gate and persistent worker registration.
Each admission conditionally updates the gate and creates a worker record in
one same-partition transaction; draining conditionally changes the same gate.
Local tests force both race orderings and exercise an actual Tables SDK's
offline batch request construction, uncertain responses and readback failures.
There are no automatic retries or participant removal. A lost response can
leave a record or closed gate even though the caller receives an error.

This is not distributed authorization: the gate is not atomically or durably
bound to the existing run lock, worker identity or permissions; a recorded admission does not permit
processing; draining does not revoke or stop previously admitted workers; and
there is no proof that an external operation has finished. No recovery, marker
release or live processing may rely on it. It is not wired into the runner or
Function package. It does not change Sequential or Parallel. Real Table
transactions, concurrency, retries and service behavior are untested; all
registrations share one run partition and gate, which may become a contention
and throughput bottleneck. Records and identifiers require protection and
retention controls. Registration performs two point reads and one two-operation
batch before SDK retries; initialization and draining each add writes and
readback. Actual Azure pricing, transaction counts and throughput are
unmeasured. The expanded offline selection passed 298 tests; Pylance found no
syntax errors but still reports a missing Azure Tables import in its editor
environment. No Azure operations, deployment, live data or AI costs occurred.

Audit delta page-cycle protection, 21 Dec: the shared offline page consumer
now rejects next links that revisit any page in the current batch, even when
the caller supplies pages without the Graph reader. A repeated final delta
checkpoint is still allowed. Fictional tests demonstrate self-loops and
longer cycles fail without clearing prior blockers or advancing the SQLite
checkpoint; the in-memory observation also remains unchanged. Visited links
are retained for the batch, so memory grows with page count. This is not a
page, time or cost limit, a protected cloud checkpoint, or authorization to
process. The targeted offline suite passed 282 tests. No cloud requests or AI
calls were made; real Graph behavior, throughput and costs remain unverified.

Snapshot failure quarantine, 21 Dec: after a claimed job fails to read or
restore its snapshot, the unconnected worker now checks coordination and
attempts the same conditional, read-back-verified quarantine used for
processor failures. It records only the generic `snapshot_failure` reason;
the original exception is raised and no handler or acknowledgement is invoked.
If coordination or quarantine fails, both errors are surfaced and the job
may remain claimed or the update may be uncertain. A conflicting transition
is not overwritten. Fictional tests cover corrupted and invalid snapshots,
coordination loss, failed and uncertain quarantine, and a conflicting update.
The targeted offline suite passed 280 tests; Pylance found no syntax errors
and still reports a missing Azure Tables import in the editor environment.
Each attempted quarantine adds a coordination check, Table read, conditional
write and verification read; real Azure behavior and charges are unmeasured.
This does not authorize retries, fence external writes or release the marker.
No live processing, cloud operations, deployment or AI calls were performed.

Reconciliation inspection, 21 Dec: newly detected conflicting job metadata
is now recorded with a `metadata_conflict` reason. The existing read-only
job/message inspection reports recorded prior state and reason for
reconciliation jobs, including `processor_failure`; missing older fields
remain unknown rather than being inferred. Invalid or inconsistent details
raise an error. Fictional tests check both causes, older records and that
inspection does not modify jobs or publish messages. This extends the local
reconciliation observation shape; it does not check external effects or
authorize retries, acknowledgements or marker release. Inspection still costs
one Table read per call; actual Azure costs and behavior remain unmeasured.
The targeted offline suite passed 277 tests. No cloud operations or AI calls
were made.

Terminal outcome validation, 21 Dec: the unconnected storage finish operation
now rejects a supplied processing status that contradicts its completed or
held outcome before updating the job. A fictional regression test exposed
the issue and checks both contradictions leave the claim unchanged so it
can still be finished correctly. Missing statuses
remain supported for compatibility and require investigation; this does not
authorize retries, acknowledge messages, or prove that external writes stopped.
The targeted offline suite passed 275 tests. No cloud operations or AI calls
were made; actual transaction charges and distributed behavior remain unverified.

Snapshot restore validation, 21 Dec: bounded discovery staging now checks the
verified frozen snapshot with the same rule and reference-list restoration
used by the worker before writing any jobs. Fictional tests cover invalid
snapshot shape, invalid rules and non-normalised reference lists, with no
jobs or queue messages created; valid snapshots still stage normally. This
adds no cloud resources or AI calls. Actual Azure behavior and charges remain
unmeasured, and this check does not address the distributed coordination,
external-write fencing or discovery completion limitations below.

Bounded discovery staging, 21 Dec: an unconnected storage helper accepts a
caller-supplied list of up to 1,000 document/email sources, validates all
entries and duplicates within that batch, captures their metadata, and checks
the frozen snapshot's digest and outer shape before writing pending jobs.
It accepts the existing connected-source record shapes in fictional tests
and uses the existing idempotent job creation and conflicting-metadata
reconciliation behavior. It never publishes Queue messages. Its observed
count includes matching jobs already present; an empty or successful batch
does not prove source discovery, a pass or a run is complete.

Writes are not atomic across the batch. A failure can leave earlier jobs or
an uncertain write; replay can safely encounter matching jobs, but conflicting
metadata can move an existing claim to reconciliation and does not stop or
fence external operations. Duplicate sources across separate batches are not
detected as discovery errors. No enumeration, eligibility checking, durable
cursor, distributed coordinator, publish gate, source-freeze guarantee or
completion protocol is added. Do not use this helper with live data or wire it
to a runner yet. Existing Sequential and Parallel behavior remains unchanged.

Each invocation reads the snapshot once and attempts up to one Table create per
source; duplicates or conflicts add Table reads and possibly conditional
writes. SDK retries, source metadata sizes, elapsed time and costs are not
bounded by the item count, and actual Azure behavior and charges are
unmeasured. Validation: 273 targeted POC tests passed with fictional data and
in-memory clients, including actual connected-source shapes, invalid input,
snapshot mismatch, partial writes and replay. Pylance found no syntax errors;
its editor environment still reports a missing azure.data.tables import.
No live data, cloud operations, deployment or AI costs were involved.

Offline Queue SDK validation, 21 Dec: local tests now exercise the real Azure
QueueClient through a wholly in-memory transport and fictional XML responses.
They cover one-message receive and acknowledgement, a visibility-only
renewal with no message-content rewrite, use of the renewed receipt for
deletion, and both a synthetic 404 and lost-response error on renewal. After
either renewal error the local receipt is invalidated before claim or
acknowledgement. These are SDK/request-shape checks, not tests of Azure
service behavior, receipt exclusivity, retries, expiry, concurrency or
end-to-end processing.

The local tests used azure-storage-queue 12.18.2 and azure-core 1.41.0 from
session-only dependencies. Other supported SDK versions, real Azure/Azurite
behavior, production throughput and actual transaction costs remain
unverified. The targeted POC selection passed 261 tests; Pylance found no
test syntax errors but its editor environment still reports a missing
azure.storage.queue import. No live data, network calls, deployment, cloud
resources or AI costs were involved. The worker remains unconnected and
Enterprise disabled.

Source-level synthetic audit observations, 21 Dec: the local SQLite delta
experiment now retains fictional source identifiers for source-specific
document and email blockers, alongside global blocker kinds. Indexed lookups
report whether a selected source or a global condition was observed; changes
and rebuilds update identities atomically with the checkpoint. Unknown
classifier kinds stop the batch rather than being ignored. Lookups are blocked
before initial enumeration and during required resynchronization.

The observations were compared against existing per-item audit checks using
fictional records, including global, ambiguous and source-specific cases,
duplicate blockers, later identity changes and interrupted updates. The
existing checks remain unchanged. The SQLite query planner used the new
indexes in local checks; this is not a performance or throughput benchmark.
Results are point-in-time, can become stale, are not authorization and cannot
replace those checks. This unencrypted synthetic database now contains source
identifiers and must never contain real audit data, identifiers or links.
Older simulation schemas are refused without migrating saved data; use a new
fictional database. Protected cloud storage, source privacy, synchronization,
distributed fencing and production costs remain unresolved.

Validation: 258 targeted POC tests passed; Pylance found no syntax errors and
no simulation diagnostics. No live data, Graph or cloud requests, deployment
or AI costs were involved. Future storage and request costs are unmeasured.

Audit rebuild start, 21 Dec: the synthetic SQLite simulation now records its
originally supplied initial-enumeration link separately from its advancing
checkpoint. After expiry, rebuild refuses any different starting link before
consuming pages, including after reopening the database. It also rejects an
initializing checkpoint that does not match the saved initial link. A test
first reproduced an incorrect transition to active from a later checkpoint.
Prior simulation schemas lack the new field and are rejected without migrating
their checkpoint or issues; use a new fictional database.

The simulation does not establish that the caller initially supplied the true
Graph initial URL; its unprotected database can be changed and it remains for
fictional data only. This check is not an integrity guarantee, proof of
complete discovery, authorization or a production recovery design. Previously
successful entries remain untracked and real Graph/SQLite durability and
concurrent distributed writers are unverified. The targeted POC suite passed
253 tests; Pylance found no syntax errors or simulation diagnostics. No live
data, Graph/cloud requests, deployment or AI costs were involved; future
production storage and request costs remain unmeasured.

Audit initialization safety, 21 Dec: the synthetic SQLite audit simulation
now starts in an explicit initializing state. A summary is unavailable until
the first complete delta enumeration commits its observations and checkpoint
atomically. Interrupted or invalid pages leave initialization incomplete;
expiry transitions to the existing resynchronization-required state, and
only a complete synthetic rebuild can return it to active. Position remains
available during initialization so the first pages can be requested, but it
does not authorize processing. Existing simulation schemas without the new
state are rejected without migrating their saved checkpoint or issues; use a
new fictional database rather than deleting or modifying an old one.

Validation: the prior premature active state was reproduced with a failing
test; the targeted POC selection now passes 251 tests. The new tests cover
initialization, interrupted pages, expiry and rebuild, and preserving old
simulation data when rejecting its schema. Pylance found no syntax errors and
no diagnostics in the simulation. This remains an unencrypted synthetic-only
SQLite experiment, not a protected cloud checkpoint or authorization scheme.
No live data, cloud resources, deployment, Graph requests or AI costs were
involved; production storage and operating costs remain unmeasured.

Offline Azure Tables SDK paging validation, 21 Dec: added tests using the real
TableClient with a fictional endpoint and a wholly in-memory transport. They
exercise the SDK's query serialization, empty continuation pages, dictionary
tokens with nullable components, resumed filters and page sizes, entity ETag
conversion, missing-version rejection and a surfaced transport failure. No
network connection is made. These tests complement the existing in-memory
client tests; they do not prove Azure or emulator behavior, retry limits,
concurrency, throughput or client-environment compatibility.

The local test used azure-data-tables 12.7.0 and azure-core 1.41.0 from the
session-only dependencies; the full supported SDK version range is unverified.
The targeted POC selection passed 248 tests. Pylance found no syntax errors;
its editor environment still reports a missing azure.data.tables import.
No application behavior or deployment changed, and there were no cloud requests,
resources or costs.

Page-bounded investigation, 21 Dec: a separate unconnected, read-only helper
lists job IDs in claimed, held or reconciliation state, one logical Table
page at a time. Its continuation binds the run, state, shard and fixed page
size, and uses the same validated page reader as the existing pending-job page
rescan. Empty pages with continuations are retained; invalid records, repeated
immediate tokens and interrupted pages fail without returning a partial list.
Existing pending-page cursor shape and public signature are unchanged.

Only job IDs are returned, not names, source metadata or claim tokens. These
IDs are deterministic and can be correlated with sensitive data, as can the
continuation and queried Table records; restrict access and protect any logs.
The results can become stale, omit concurrent changes or discovery behind the
cursor, and are not an atomic inventory or proof of worker inactivity. They do
not authorize acknowledgement, retry, reconciliation actions or marker release.
The cursor is not durable or tamper-protected and longer continuation cycles
are not detected. A full pass makes at least 256 logical Table page requests;
SDK retries, elapsed time and transaction costs are unbounded and unmeasured.
No live Azure or emulator paging has been verified, and the helper must not be
scheduled or used on live data yet.

Validation: 244 targeted POC tests passed using fictional data and in-memory
clients, including read-only behavior, empty continuation pages, state/run/page
cursor mismatches, changing states, duplicate records and interrupted pages.
Pylance found no syntax errors; the editor still reports a missing
azure.data.tables import. No cloud requests, deployment, live processing or
AI costs occurred. When invoked in a cloud environment, each call incurs at
least one Table page query plus potential retries; actual pricing is unmeasured.

Page-bounded pending-job republication, 21 Dec: a separate unconnected helper
uses the Azure Table SDK's service continuation to process at most one logical
page and send at most 1-1000 messages per call. Its cursor binds the run, shard
and fixed page size; the query filter and page size stay unchanged when
resuming a service continuation. It preserves the installed SDK's dictionary
token (including nullable components), handles empty pages with continuations,
and validates the whole page, ordering, job records and continuation before
sending. The prior batch and unbounded helpers remain unchanged and do not
have a service-page limit.

The cursor is neither durable nor tamper-protected and is not evidence that
discovery or processing is complete. Concurrent changes can be missed; query
or send failures return no new cursor, and replay can duplicate sends. The
page limit does not bound SDK retries, rows scanned by Azure, elapsed time or
transaction costs. The immediate repeated token is rejected, but longer
continuation cycles are not tracked across calls. Queue messages remain
non-expiring; conditional claims do not fence external writes. Use only with
fictional local tests: no emulator or real Azure paging, cost or performance
has been verified. No cloud requests, resources, live data or AI costs were
involved in this local change. The targeted POC selection passed 239 tests;
Pylance found no syntax errors in the changed Python files. Its editor
environment still reports a missing azure.data.tables import.

Bounded pending-job republication, 21 Dec: a separate unconnected helper
scans pending Table jobs in partition/row-key order, with caller-supplied
limits on sends and partitions queried per call. It returns counts and a
run-bound continuation so the caller can resume within or after a partition.
It validates limits, cursor shape, row ordering and returned job envelopes.
Existing unbounded republication remains unchanged.

This is not a durable scheduler or completion check. The cursor is not
tamper-protected and a forged or lost cursor can skip or repeat jobs. New
jobs inserted behind the cursor, concurrent state changes, or an unfinished
discovery can make a pass incomplete. Query or send errors are surfaced
without a new cursor, but already-sent messages remain; repeating a batch
can create duplicates. Conditional claims do not fence external writes.
Queue messages still do not expire and repeated passes can accumulate them.
Protect cursor values and job metadata. No automatic replay, acknowledgement,
operator recovery or marker release is authorized.

The limits bound successful sends and distinct partitions per call, not the
number of Azure Table paging requests, records scanned, runtime or spending.
A Table iterator can fetch additional pages, including when filters match
few records. Each send remains a Queue transaction; actual costs and speed
are unmeasured. Microsoft documents Table query order as PartitionKey then
RowKey and notes continuation/paging behaviour:
https://learn.microsoft.com/en-us/rest/api/storageservices/querying-tables-and-entities
The SDK query signature was checked locally; actual Azure or emulator
behaviour has not been tested.

Validation: 232 targeted POC tests passed using fictional data and in-memory
clients, including within-partition continuation, limits, invalid cursors,
duplicate rows, uncertain sends, interrupted pages and claim races. Pylance
found no syntax errors in the changed files; the editor's existing missing
azure.data.tables import still requires environment verification. No live
processing, cloud requests, provisioning, deployment or AI costs occurred.

Worker inventory observation, 21 Dec: an unconnected, read-only Table scan
counts the five job states for a specified run and reports how many terminal
jobs lack a recorded processing status. It validates existing record envelopes
and terminal status consistency, rejects duplicate and cross-partition rows,
and propagates query/paging failures without returning partial counts. It
returns no source identifiers or claim tokens and performs no queue or Table
writes. Empty counts do not mean discovery or a run is complete.

The scan is not an atomic snapshot: jobs can change or discovery can continue
during enumeration. It cannot prove the inventory is complete, verify source
metadata contents, establish worker inactivity or external side effects,
authorize acknowledgement or retry, or release a marker. It reads sensitive
job metadata; access and logs must be controlled. It performs 256 partition
queries plus paging and may read every job; duplicate detection retains job IDs
for one partition at a time. Cost, throughput and actual Azure paging and
consistency are unmeasured, so do not schedule it automatically or use it
against live data yet.

Validation: 225 targeted POC tests passed using fictional data and in-memory
clients, including multiple runs and states, missing and invalid terminal
status, duplicates, cross-partition rows and interrupted enumeration. The
installed SDK's query signature was checked; Azure itself was not contacted.
Pylance found no syntax errors and continues to report its existing missing
azure.data.tables editor import. No live processing, provisioning, deployment
or AI costs occurred.

Combined worker failures, 21 Dec: a renewal task exception previously
replaced a simultaneous processing exception at the top level, though the
processing exception remained in Python's exception context. The worker now
raises an exception group containing both, including any nested quarantine
failure, while stopping and joining the renewal task before returning. If the
other operation completes without error, the original error is still surfaced.
A renewal failure
during an already-started finish may leave a terminal record and an
unacknowledged message; it still requires reconciliation and is not retried.

Validation: the new concurrent failure test reproduced the prior behaviour;
221 targeted POC tests now pass using fictional data and in-memory clients.
They include concurrent processor/renewal failure and renewal failure during
finish. Pylance found no worker diagnostics and no syntax errors in the
changed Python files. This adds no cloud requests; no live processing,
deployment, provisioning or AI costs occurred. Distributed authorization,
in-flight write fencing and real Azure behaviour remain unverified.

Worker failure quarantine, 21 Dec: after a processor raises or returns an
invalid result, the worker rechecks coordination and attempts to move its
still-owned claim to reconciliation using an ETag-conditional Table update.
The update clears the claim token, records a generic processor-failure reason,
and is read back before being considered successful. The processor error is
always surfaced. If coordination or quarantine fails, both errors are
surfaced; the job may remain claimed or the update may have an uncertain
outcome. Neither path acknowledges the message or permits automatic retry.
Snapshot failures were not automatically quarantined by that change; see the
later snapshot failure quarantine entry above. Coordination failures and
finish/acknowledgement failures are not automatically quarantined.

Quarantine is only a conservative job-state transition: it does not stop or
fence in-flight external operations, prove they failed, authorize a retry,
resolve an audit or clear an Enterprise marker. Actual Azure conditional-write,
readback and exception behaviour remain untested. Each attempted quarantine
adds one coordination Blob-property read, a Table point read, a conditional
Table update and a verification read, before failures or retries; successful
processing adds none. Costs and frequency are unmeasured.

Validation: 219 targeted POC tests passed with fictional data and in-memory
clients, including stale claims, uncertain writes, failed readback, failed
coordination and preserved processor errors. Pylance found no worker diagnostics
and reported the existing missing azure.data.tables import in the editor
environment; tests used session-only SDK dependencies. No live processing,
cloud requests, deployment, provisioning or AI costs occurred.

Worker visibility deadline, 21 Dec: the local one-message receiver records a
monotonic timestamp before the receive request and derives a conservative
deadline from it and the requested timeout. The tracked receipt checks this
deadline around coordination, before renewal and before acknowledgement;
worker coordination checkpoints prevent starting a handler or finishing a
claim after a detected expiry. Successful renewal derives the new deadline
from before the update request and is rejected if the old deadline passed
while the update was in flight. A timed-out acknowledgement or an update with
uncertain outcome remains for reconciliation. Periodic renewal requires
tracked timing; the older direct helper without receive timing remains
untracked and must not be used for live work.

These are local fail-closed checkpoints, not a distributed lease or a
guarantee of visibility. A process pause or network operation can cross a
deadline after a check; an already-started SharePoint, mailbox, Table or Queue
write cannot be fenced by this clock. Monotonic-clock behaviour during host
suspension, client/service timing and actual Azure Queue behaviour are not
validated. Recovery of a claimed or terminal job is still required; an
expired observation must never authorize retry or marker clearing. No extra
cloud operations are added by the deadline checks, although conservative
failures may increase reconciliation work.

Validation: 214 targeted POC tests passed with fictional data, mocked services
and the session-only SDK installation. Tests include slow receives, expired
processing and verification, deadline extension, delayed renewal and expiry
during coordination. Pylance reported no worker diagnostics, no syntax errors
in the changed files and compatible call sites for the modified signatures.
No live processing, cloud requests, deployment, provisioning or AI costs occurred.

Periodic worker visibility renewal, 21 Dec: the local one-message path can
optionally start a renewal task with an explicitly supplied visibility timeout
and a positive whole-second interval shorter than that timeout. Existing
callers without an interval retain the previous behaviour. Invalid settings
fail before receiving a message. The task is stopped and joined before
acknowledgement; a renewal error is surfaced and the receipt owner blocks a
subsequent completion checkpoint or acknowledgement. If failure occurs after
the final checkpoint, a terminal record may still require reconciliation.
Processing exceptions also stop the renewal task and do not acknowledge.

This is a local implementation, not a visibility guarantee. The interval
does not account for time already elapsed after receipt, scheduler pauses,
network timeouts, retries or Azure server timing. A blocked SDK update can
delay worker shutdown. Each active opted-in message currently uses a thread;
resource usage at scale has not been measured. A handler cannot be forcibly
stopped and may continue external writes after renewal failure. The scheduler,
distributed ownership, bounded operations, recovery and Azure behaviour need
further design and tests; Enterprise remains disabled and this is not packaged.

Every renewal attempt adds one Queue update and one Blob coordination check
before retries; counts depend on processing duration and configured interval.
No frequency, price or throughput has been validated. Tests used fictional
data and mocked services; 207 targeted POC tests passed. Pylance reported no
worker diagnostics, no syntax errors in the test, and compatible call sites
for all three changed worker functions. No cloud calls, processing, provisioning,
deployment or AI charges occurred.

Worker receipt ownership, 21 Dec: the local received-message path now wraps
each delivery in an in-process receipt owner. Its lock serializes explicit
visibility updates, coordination checks and the verified acknowledgement;
acknowledgement uses the latest returned receipt. A failed or uncertain
renewal, coordination check or acknowledgement invalidates that owner. If a
renewal fails while a handler is running, the next worker checkpoint fails
before recording a terminal job, leaving the claim for reconciliation. A
completed, held, unclaimed or failed processing call closes its owner.

The caller must supply exactly one owner for each delivery and must not use a
raw or older receipt in parallel. The owner is not a distributed lock and
cannot stop an external SharePoint or mailbox write already in progress.
Failure after the final checkpoint can leave a terminal record and an
unacknowledged message; operator reconciliation is still necessary. There is
no automatic renewal, cancellation, visibility deadline guarantee, live worker
or Azure validation. Calls blocked in the SDK can delay closing the owner.
The change adds local synchronization, not cloud requests to the normal path;
explicit renewals retain the previously documented request and cost impact.

Validation: 203 targeted POC tests passed using fictional data and session-only
SDK dependencies. Tests exercised concurrent renewal and acknowledgement,
uncertain renewal during processing, uncertain deletion and unclaimed
deliveries. Pylance showed no worker diagnostics and no test syntax errors.
No processing, cloud calls, deployment, provisioning or AI costs occurred.

Worker visibility renewal, 21 Dec: an unconnected one-shot helper validates
the expected run, message and timeout, checks the current in-process
coordinator, and updates Queue visibility using the message ID and current
receipt without rewriting message contents. It returns the same content and
the new receipt. Validation rejects malformed responses and surfaces queue
errors; after an uncertain update the old receipt must not be used, because
the service may already have changed it. The caller must serialize renewal
and deletion and retain the new receipt. This helper does not implement that
ownership, periodic renewal, cancellation, distributed authorization,
external-write fencing or safe recovery, and is not connected to the receiver.
It must not be used for live processing. Actual Azure behaviour remains untested.

Each invocation adds one Blob-property coordination check and one Queue update
request, with additional cost for repeated renewal and retries; frequency,
pricing and throughput are not measured. The existing 196-test baseline passed,
then 199 targeted tests passed using fictional data and session-only SDK
dependencies. Tests covered chained receipts, acknowledgement with the latest
receipt, invalid inputs, loss of coordination, invalid responses and queue
errors. No cloud calls, provisioning, processing, deployment or AI costs occurred.
Pylance reported no worker diagnostics and no syntax errors in the two changed
Python files. Another 21 Function packaging and trigger tests passed.

Worker recovery inspection, local development: an unconnected helper validates
the expected run and work-message identifiers, then reads the job's recorded
state and, when present for a completed or held job, its processing status.
Missing terminal status is reported as missing; invalid records and read
failures raise errors. Prior terminal statuses retained on reconciliation
records are not presented as the current result. The helper does not expose
source metadata or claim tokens in its result and does not change the job,
claim it, process it, or receive or delete a message.

This is a point-in-time observation, not evidence that a worker has stopped,
external writes are absent, or a job or run has finished. It does not authorize
retry, acknowledgement, marker clearing or any other recovery action.
Its read can become stale immediately, and it is not connected to an operator
interface or automatically invoked on failures. A manual inspection incurs
one Table point read; it adds no requests to normal processing unless called.
Real service consistency, permissions and costs have not been tested or priced.

Validation: 196 targeted local POC tests passed, including state observation,
missing and invalid results, cross-run messages, corrupt claims and read
failures. Pylance found no syntax errors in the changed Python files and no
worker diagnostics; the existing editor reportMissingImports diagnostics for
azure.data.tables and azure.storage.queue remain. Tests used fictional data
and in-memory storage clients with session-only SDK dependencies. No live
processing, cloud calls, provisioning, deployment or AI calls occurred.

Worker receipt, local development: the unconnected worker can now check the
local coordinator and request at most one message from an Azure Queue-compatible
client, using an explicit visibility timeout. It validates the run ID and
rejects a message for another run before processing. A received message goes
through the existing claim, processor, read-back and acknowledgement checks.
An empty queue is explicitly reported as empty, not as run completion.
Invalid messages, different-run messages, unclaimed jobs and read errors are
not acknowledged; they require investigation rather than blind polling.

This is one call, not a scheduler or automatic worker pool. Visibility is
not renewed; long jobs can become visible to another worker and a stale pop
receipt can make deletion fail. An interrupted or uncertain receive, duplicate
delivery, stale claim or failed deletion still needs reconciliation. The
coordinator remains in-process and cannot fence external writes. Tests use
mock clients and one actual SDK QueueMessage object, not Azure or Azurite.
The installed SDK's receive signature and documented 1-second to 7-day
visibility range were checked locally; actual service behaviour and an
appropriate operational timeout are unverified.

Cost planning: this receiver adds a Blob-property coordination read before
every receive attempt, including empty polls, plus the Queue receive operation.
For 500,000 normally completed and acknowledged jobs, the current path would
make approximately 2.5 million Blob checks (five per job), 500,000 Queue
receives and 500,000 Queue deletes, plus at least 500,000 additional Table
verification reads and other work. Empty polls, retries and duplicates add
more. These are counts derived from code, not measured prices or throughput.

Validation: 193 targeted POC tests and 18 Function packaging/trigger tests
passed; the 21 worker tests also passed after final test cleanup. Pylance found
no worker diagnostics or syntax errors. It reports reportMissingImports for
azure.storage.queue in the worker test: the test used the session-only Azure
SDK through PYTHONPATH, so the selected editor/deployment environment still
needs verification. No live processing, Graph/Queue calls, provisioning,
deployment or paid AI calls occurred in this step.

Audit recovery and worker acknowledgement, local development: the
synthetic-only SQLite audit simulation now persists a resynchronization-required
state after a Graph-style HTTP 410, rolling back partial changes before
recording the state. Reopening retains that state and blocks normal position,
summary and updates. A fresh synthetic rebuild commits atomically only after
all pages complete and all previously blocked audit items have been observed;
deletions, missing prior blockers, invalid pages or interruptions stop it.
Previously successful items were not retained, so their later disappearance
cannot be detected. The checkpoint is bound to the audit list and relevant
field mapping; older simulation schemas are refused, not migrated. This
fingerprint is a mismatch check, not a security or integrity guarantee.

The local worker now has an unconnected helper for an already-received queue
message. It verifies the local coordinator again and reads back the job's
completed or held status before requesting message deletion. Invalid,
unclaimed or failed work is not deleted; a failed/uncertain delete is surfaced
for reconciliation. It does not receive or renew messages, recover stale
claims, fence SharePoint/mailbox writes, or supply cross-machine coordination.
Held items still require a reliable operator reconciliation mechanism. The
Azure Queue SDK delete signature was checked locally; actual queue receipt,
visibility and deletion behaviour have not been tested with Azure or Azurite.

Potential cost impact for the new acknowledgement path: compared with the
previous worker lifecycle, each normally acknowledged terminal job adds one
Blob-property read for coordination, one Table point read and one Queue delete
request. For 500,000 such jobs that is approximately 500,000 extra operations
of each type, including about 2 million Blob checks in total for that path
(four per job), before retries or other requests. This is arithmetic, not
measured usage, performance or price.

Validation: 188 targeted local tests passed, including expired checkpoints,
interrupted rebuilds, missing prior blockers, different audit-list bindings,
unverified worker completion, deletion failures and lost coordination.
Another 18 Function packaging and trigger tests passed. Pylance reported no
diagnostics in the worker or simulation and no syntax errors in the other
changed Python files. It could not load the reader test for its syntax tool;
Python's AST parser and the test runner successfully parsed and ran it.
Pylance also reports reportMissingImports for azure.data.tables in
enterprise_storage.py; the tests used the session-only SDK installation via
PYTHONPATH. Verify the selected editor/deployment environment and dependencies
before release rather than assuming that import is available there.
These are local tests with fictional data, not evidence of Azure durability,
Graph consistency, distributed safety or 500,000-item throughput. No live
processing, cloud provisioning, deployment or AI calls occurred this step.

Audit delta reader foundation: enterprise_audit_delta_reader.py can consume
Graph-style paged responses through the existing Graph client. It validates
the HTTPS host and configured list endpoint on initial and continuation links,
rejects repeated/malformed pages, disallows redirects for these reads and
raises a distinct resynchronization-required error on HTTP 410. Errors do not
include continuation links. It can feed the observational index but is not
wired into the runner or deployed. An incomplete read leaves the previous
observation/checkpoint unchanged, which may be stale and is not authorization.
The shared Graph client's default redirect behaviour remains unchanged for
other callers; review their redirect handling separately before live use.

Validation: 743 POC tests passed before a final redirect-handler test was
added; all eight reader/redirect tests then passed. Eighteen Function
packaging/trigger tests passed on Python 3.15 and two endpoint tests separately
on Python 3.12; the combined Function suite remains unverified. Pylance found
no syntax errors, no reader diagnostics and four compatible resolved Graph
request call sites. One redirect test initially reached Microsoft Graph
unintentionally with the literal fictional token and fictional path; it
returned HTTP 401. No real credentials or audit records were sent or read.
The test was corrected to block real HTTPS access and now passes. No AI calls,
live processing or deployment occurred; no Graph transaction cost was
measured.

Real Graph delta field shapes and list paging remain unverified, including
whether optional empty fields are returned. The strict field requirement and
exact endpoint restriction may reject valid responses and must be tested in
an approved environment. HTTP 410 is detected but full resynchronization is
not implemented. Cloud checkpoint protection, concurrent writer coordination,
external-write fencing, throttling behaviour and costs remain open; the
existing audit checks remain in place and Enterprise remains blocked.

Audit checkpoint recovery simulation: added a synthetic-only SQLite
experiment, separate from the live runner and Azure Storage design. It
commits fictional audit issue updates, continuation and revision together in
one local database transaction. An expected revision rejects stale writers
even when the continuation value is unchanged. The in-memory and SQLite
experiments share the same page validation and audit classification logic.

Tests verified reopening a committed checkpoint, rollback of incomplete and
invalid batches, forced termination of a writer process during an uncommitted
batch, and two competing local writers. The forced-exit test is not a test of
machine power loss, Azure Storage durability or distributed worker fencing.
The simulation retains issue IDs and checkpoint values in an unencrypted local
database and may create journals: never use real records, identifiers or Graph
links. It holds a local database transaction while consuming supplied pages;
this is not a production synchronization architecture or scalability result.

Validation: 154 targeted local tests passed, including existing worker and
mode regression tests. The seven new checkpoint tests also passed when run
from the repository root; Pylance found no syntax errors in the new/changed
Python files and no diagnostics in the simulation. No Graph or Azure calls,
live processing, deployment or AI charges occurred. Actual storage, compute
and Graph costs remain unmeasured. Production work still needs a protected,
durable cloud design, verified Graph integration and full-resync handling,
safe cross-mode coordination and external-write reconciliation.

Audit change-tracking prototype: enterprise_audit_delta.py now accepts
synthetic, caller-supplied pages in memory; it is not a Graph client and is
not wired into processing. It checks the requested page sequence and requires
all six fields used by the audit classifiers, applies the last observation
for repeated item IDs, and updates its observation and continuation only
after a complete batch. It stops for reconciliation on deleted audit records.
Invalid pages, missing fields or interrupted reads leave the previous
observation unchanged, but that previous observation may be stale and must
never authorize processing. Successful entries are not retained; audit IDs,
issue kinds and continuation values are kept in memory and need protection.
Memory grows with blocked records and pending changes.

Validation: 141 targeted local POC tests passed. They include multi-page
updates, duplicate IDs, deleted and incomplete records, interrupted pages,
comparison with fresh observations, and 500,000 fictional entries (499,999
successful). This is not a measurement of live SharePoint performance,
worst-case memory or cost. Pylance found no syntax errors in the new files
and no diagnostics in the prototype. No live audit reads, cloud calls, AI
charges or deployments occurred.

Still required: a real, authorized Graph adapter with verified field shapes
(including whether absent optional fields are returned), trustworthy initial
enumeration, 410/full-resync handling, protected durable transactional
checkpoints and crash recovery. Handling changes during/after synchronization,
all writers and external side effects remains unresolved; delta tracking alone
cannot prove the index is current or fence a worker. Costs, throttling,
permissions and Azure behaviour remain unmeasured. Existing per-item checks
remain in place and Enterprise remains blocked.

Audit observation, next step: the local preflight now provides an in-memory
aggregate summary of every observed issue by kind, in addition to distinct
blocked-source counts. This helps estimate reconciliation work without
including identifiers in the summary; the index itself still contains
sensitive identifiers. The same record can count in both document and email
classifications, and a repeated record is counted on every observation. An
empty count is not proof of a safe or complete audit state. Tests show an
earlier summary remains stale when an audit changes; a subsequent read can
observe the new state but still is not an authorization. No log or report is
automatically written. Validation: 134 targeted local POC tests passed and
Pylance found no syntax errors in the two changed Python files. There were no
live audit reads, deployments, paid AI calls or cloud transactions.

Potential synchronization research: Microsoft Graph list-item delta supports
an initial paged enumeration and later change retrieval using a delta link.
Microsoft documents repeated items (last occurrence wins), deletions, and 410
responses requiring a fresh enumeration:
https://learn.microsoft.com/en-us/graph/api/listitem-delta?view=graph-rest-1.0
This is a candidate for investigation, not an implemented or approved design.
It does not itself prevent concurrent audit writes or prove an index is
current at the instant a worker acts. Before relying on it, design protected,
durable checkpointing, interrupted-page recovery, initial migration, access
controls, concurrent writer coordination and fail-closed resynchronization.
Deleted audit entries may require reconciliation, not automatic acceptance
as cleared blockers. Verify returned fields, API behaviour, throttling,
permissions, timing and costs in an approved test environment. Keep existing
per-item checks and Enterprise disabled until the complete safety design is
implemented and verified.

Audit redesign foundation: added a local, unconnected one-pass observation of
the existing audit list. It records the first observed blocker per document or
email identity and the first global blocker; successful records are not kept.
Counts are distinct blocked identities, with global blockers separate. Source
and audit IDs are sensitive operational data: the index is in memory only and
must not be logged or persisted without a suitable protection design. Memory
can grow with the number of distinct blocked identities.

Existing document and email checks share the same per-record classification
logic and continue to run as before. The observation is NOT an authorization,
a consistent point-in-time snapshot or proof of run completion; audits can
change during or after enumeration. Do not remove the live per-item checks
until cross-mode coordination, audit change detection and reconciliation have
been designed and verified. Per-item scans remain a scalability bottleneck.

Validation: 720 local POC tests passed, including a one-pass synthetic stream
of 500,000 fictional audit entries; this is not evidence of SharePoint paging,
worst-case memory, real throughput or costs. The original and refactored
checks matched in 3,456 synthetic edge-case comparisons. Pylance reported no
syntax errors in the changed Python files. Function validation passed in two
separate environments: 18 packaging/trigger tests under Python 3.15 and two
endpoint tests under Python 3.12. A combined Python 3.12 run failed because
its isolated interpreter lacked tzdata and openpyxl, so a complete Function
suite in one fully provisioned environment remains unverified. No live audit
records were read or changed, and no cloud or AI charges were incurred by this
local test. Actual SharePoint requests, storage and worker costs remain
unmeasured; an authoritative audit index or indexed schema and synchronization
strategy still need design and staged validation.

The user wants the existing Redaction Initiation Processing Mode choices
Sequential and Parallel retained, alongside an Enterprise option. Enterprise
must cover documents and emails. Its rules and reference lists are to be frozen
at run start; changes apply to the next run. A 72-hour target for 500,000 items,
with 24 hours as a stretch, is a planning hypothesis, not a commitment.
Human review may continue after automated processing has finished.

The user added an Enterprise choice and a plain-text Processing Mode column to
Redaction Runs. Local code now accepts the extra choice while blocking an
Enterprise start until its processing path exists, and records the selected
mode on new audit entries. The deployed code has not been verified or updated;
its existing strict choice validation may block all modes with the extra choice.
Do not start a live run until compatibility is safely deployed and verified.
Existing audit entries have not been rewritten.

An isolated, synthetic-only SQLite prototype tested 500 fictional document and
email jobs, concurrent claims, a frozen snapshot, changed source versions and
interrupted claims held for reconciliation. This is not a production queue or
evidence of real-world throughput. The agreed candidate enterprise stack uses
Azure Storage Queues for work, Azure Table Storage for progress and protected
Blob Storage for snapshots. It still needs implementation, security review,
quota assessment, integration and staged testing.

Local storage foundation, 18 Dec: enterprise_storage.py now implements
immutable, read-back-verified snapshot blobs; sharded table job identities;
queue messages containing identifiers rather than source contents; conditional
single-worker claims; and reconciliation on conflicting source metadata. It
preserves document/email source versions and folder structure. In-memory
synthetic-client tests exercise these contracts, including competing workers.
Queue messages are configured not to expire, so cleanup and retention controls
must be designed before deployment to avoid abandoned messages and ongoing cost.
The module is not connected to the runner or included in the Function
deployment. Stale claims are not automatically retried; full recovery,
cross-mode locking, durable discovery and queue reconciliation remain to build.
Azure Storage Queue and Table SDK dependencies were added to POC requirements;
they were installed only in the session workspace for tests. An actual Azure
Storage emulator and deployed services have not been tested.
Validation: 676 POC tests passed before the final queue-lifetime/duplicate
delivery test was added; the nine storage-foundation tests then passed, as did
18 Function packaging and trigger tests. The session-only SDK installation
initially reported a cryptography/MSAL version conflict; cryptography 50.0.2
was installed in that session directory and both imports succeeded. A clean
deployment dependency resolution still needs verification before release.

Additional local Enterprise preparation: new audit references combine a unique
run ID with a source-bound job ID, avoiding the existing minute-by-minute
collision wait between independent workers. Duplicate references stop for
reconciliation; pre-AI document audit recovery checks the mode and identity.
Frozen snapshots can now be restored to the validated rules and reference sets
without rereading the live lists. The existing timestamp-based run cost
summary does not yet support Enterprise references; design Enterprise cost
reporting against the authoritative job inventory before release.
The Enterprise worker, cross-mode lock and automatic run dispatch remain
unimplemented, so Enterprise mode is still blocked.
Local validation after this step: 685 POC tests passed. The Function build and
trigger tests passed with the available Python 3.15 environment; the two
Function endpoint tests passed separately with Python 3.12 and the pinned
azure-functions 1.26.0 dependency. A complete Function suite was not run in
one supported environment. These tests do not validate real Azure behaviour.

Next local step, 18 Dec: the storage foundation can rescan the 256 job
partitions of a run and resend pending jobs after interrupted dispatch. A
lost queue response can cause duplicates; conditional claims still allow
only one claimant. The scan does not recover an interrupted claim, establish
that discovery finished, or prove that a run is complete. It is not scheduled
or connected to a worker. Tests use in-memory clients and include a lost
queue response, a racing claim, invalid metadata and isolation from other
runs. Each scan incurs table queries and repeated scans can add non-expiring
queue messages; control the frequency, budget and cleanup before deployment.
The targeted local Enterprise and existing-mode tests passed (187 tests).
Azurite and Docker were not found on the current command path; actual Azure
Storage paging, concurrency and failure behaviour remain unverified.

Worker development, 18 Dec: enterprise_worker.py implements an unconnected
single-message lifecycle. It checks message shape and IDs, conditionally claims
the job, verifies and restores the run snapshot, dispatches to a document or
email handler and records a status with the job. Synthetic handlers are used
in tests; the existing processors are not connected. Success is recorded as
completed, while review, stop, uncertainty and pending verification statuses
are held. Invalid messages do not claim work; exceptions, invalid snapshots or
unexpected results leave a claim for reconciliation. A duplicate delivery
does not start a second handler. "Not claimed" is not proof of completion and
must not automatically acknowledge a queue message.

The worker does not yet receive or delete queue messages, create real audit
records, check the global run lock or fence external side effects. An
invalidated claim cannot be marked complete, but this alone cannot stop a
handler that has already started external writes. It is not in the Function
deployment and Enterprise remains blocked. Worker tests use in-memory storage
and fictional inputs; no real files, AI services or cloud resources were used.
The targeted worker, storage, snapshot, audit and mode suites passed 194 tests.

Coordination development, 18 Dec: cloud_lock.py now has an unconnected,
lease-protected Enterprise run marker on the existing coordination blob.
Updated timer batches and resets refuse to enter if that marker is present,
including after a lease break. Writing the marker requires the acquired lock,
preserves other metadata, verifies the write and retains the lease even if the
write outcome is uncertain or the surrounding context exits normally. There
is deliberately no marker-clearing or resume operation until a safe way to
establish that workers have stopped and their effects are reconciled is built.
The existing Sequential and Parallel code paths remain available when there is
no marker. A failed coordination read blocks entry or release rather than
assuming the run is clear.

This is only the first coordination barrier: it is not connected to Enterprise
startup, worker authorization, queue handling or external-write fencing.
Older deployments do not check the marker, and manual single-item commands use
their own local lock rather than this shared cloud lock. Do not run Enterprise
or claim cross-mode protection until every relevant path is coordinated and
the updated deployment is verified. Tests use mock blob clients, not Azurite
or Azure; a lease or marker must never be manually cleared as a substitute for
reconciling worker activity and side effects.
Validation: 704 local POC tests passed, including explicit checks that both
existing batch modes stop before claiming their control item when an
Enterprise marker exists. Another 18 Function packaging and trigger tests
passed, plus two endpoint tests separately on Python 3.12. The complete
Function suite has not been run together in a supported environment.
The updated shared lock performs additional Blob metadata reads on entry and
successful exit; their actual Azure transaction costs remain unmeasured.

Local worker coordination, 18 Dec: the unconnected worker now checks the
matching, read-back-verified Enterprise run and coordinator's active lease
before claiming, before calling its synthetic handler and before finishing.
An unavailable lease or wrong run prevents a new claim; a lost lease after a
claim leaves the job for reconciliation. The worker and coordinator currently
share a Python object, so this is not cross-machine worker authorization.
Checking before and after a handler does not fence an external write that is
already underway, and there is still no safe release, queue consumer or live
processor integration. Enterprise remains blocked.

Each normally completed claimed job makes three additional Blob property
reads for these checks: approximately 1.5 million reads for 500,000 jobs,
before duplicate deliveries, retries or other requests. This is a calculation,
not a measured workload or price; assess throughput, costs and a safe
distributed design before deployment. Tests use synthetic handlers and mock
Blob clients; the actual Azure lease behaviour remains unverified here.
Validation: 219 targeted POC tests and 18 Function packaging and trigger
tests passed after this change. The two worker kinds were checked against the
same mocked coordinator, including lease loss and a mismatched run.

Enterprise processor adapters, 18 Dec: enterprise_processors.py connects the
local worker interface to the existing document and email processing functions
with a separate Enterprise-mode audit object per job. It passes the verified
frozen rules, reference lists, source identity and versions through the
existing processing paths. Unlike the existing email retry path, it blocks a
message with a previous unresolved audit rather than automatically retrying it.
Synthetic in-memory tests exercise a folder stop, pending email hold, changed
source versions and an unresolved email audit. No live runner or queue
consumer uses these adapters; Enterprise remains disabled.

The adapters still perform the existing per-item audit-list scans (and audit
setup), which can become extremely expensive as the list grows. This has not
been measured and must be redesigned or proven suitable before any large run;
the worker and adapters are not evidence of 500,000-item scalability.
The run lock remains in-process only and cannot fence external side effects.
Validation: 245 targeted POC tests and 18 Function packaging and trigger tests
passed. The adapter tests exercised existing processing and audit code using
fictional in-memory sources; they did not test AI assessment or live Azure.

Cost: no paid AI calls, cloud provisioning or live processing were performed
for this prototype. Azure queue, table, blob, compute, AI, monitoring and human
review costs remain unmeasured; obtain prices and measure representative
usage before setting a budget or promising completion time.

The work is local on branch enterprizeMethod_1, not yet committed, pushed or
deployed. The separate narrow document-assessment retry is committed to main,
but has not been deployed or run against the existing uncertain audit entries.
The ten uncertain outcomes have not been cleared.

At that time this file was ignored by Git and existed locally only; see the
current handover above for its status. Do not upload it, or other local files,
without reviewing them for sensitive information and obtaining approval.

GitHub check: the three available remote branch heads matched the local remote
references, and main, parallel_try17Dec and enterprizeMethod_1 each contained
the same 104 tracked files at the time checked. No tracked files were deleted
locally. Project Notes.md and GitHub Help Guide.md were not tracked in the
available branch histories. Other ignored paths include the stakeholder briefs,
local configuration, synthetic data and evidence, and generated deployment
packages. Git collapses ignored directories in this inventory, so its 55 paths
are not a count of the individual files inside them. Current enterprise edits
and prototype files also remain uncommitted and are not on GitHub.

## Latest run and stakeholder brief - 16 Dec 2026

Read-only audit snapshot: three consecutive batches (audits 673-768) contain
94 distinct document attempts and two separate email attempts. Documents:
78 Success, one To Be Checked, 14 Uncertain and one Stopped; no Fail or
Pending. The two emails recorded Success. The document audit window was
21:05:27-21:47:49 UTC (42 min 22 sec), from first audit creation to last
modification. Document estimated AI cost totalled US$1.5066517; the emails
added US$0.076084. These are audit figures, not billed costs or verified
redaction accuracy. Thirty-one document source IDs overlap the prior 32-document
brief sample; output accuracy, source content versions and destinations were
not independently reconciled for this cohort.

The [16 Dec Word brief](./RedactIT%20POC%20Brief%20-%2016%20Dec%202026.docx)
and [PDF brief](./RedactIT%20POC%20Brief%20-%2016%20Dec%202026.pdf) use the
latest document outcomes, audit window and estimated token cost while retaining
the separately identified 50-file synthetic evidence and its safety findings.
The PDF was rendered in Word and checked as seven pages with both diagrams.
No processing, deployment, control, audit or source data was changed.

## 17 Dec review of Dec 16 Uncertain outcomes

Read-only review of audits 673-768 confirmed 14 Uncertain document outcomes:
one PDF response-shape error; four unresolved person/recheck cases; three
workbook assessment/diagnostic validation failures; one medical-association
recheck that could not rule out a listed-person link; three Word files with
unsupported drawing content; one PowerPoint above the POC size limit; and one
Excel Office owner/lock file mistakenly treated as a workbook. Existing audit
outcomes and SharePoint files were not changed.

The recurring Office owner/lock-file case is excluded in local source discovery
by its standard "~$" filename prefix, with a regression test; the generated
deployment staging folder was refreshed. For the PDF response-shape case, local
parsing now accepts output text split across segments only when concatenation
forms valid JSON; strict schema and content checks still apply. Regression
tests cover split JSON and reject multiple complete results. This does not
change the historical audit or prove that source 81 would pass on retry.

The other 12 remain held: their recorded reasons reflect unresolved person
matching, incomplete or contradictory model diagnostics, a possible listed
medical subject, unsupported Word drawing content, or the configured size
limit. Those holds cannot be safely cleared from the retained audit evidence.
Deployment was not started; the user will decide when the combined fixes are
ready. No processing, audit, control or source data was changed. Reprocessing
would resubmit document content to Azure AI and may update working copies and
audit records, so it remains separate from this code review.

## Linked workbook and Word image holds - 16 Dec 2026

Source 174 (audit 668) has an external workbook link, 252 linked formulas,
defined names and cached linked values. The user accepted retaining the link
without fetching it, provided available cached data is assessed and the risk
is recorded. Local settings opt in to this limited top-level XLSX handling;
the link is preserved, cached values can be stale or missing, and future
refreshed content is unassessed. Unsupported structures, email attachments and
linked workbooks needing name redaction remain held. A read-only local
extraction of source 174 fit the existing content limit; no AI request or
processing run was made.

For source 120, local code removes narrowly verified paired `cid:` image
links only from a new output copy, after assessing the embedded image. It
binds assessment to the original bytes and verifies the transformed output.
Source 114 still requires review: its grouped drawing has Office extensions,
cropping, VML shapes and nested encoded drawing formats that cannot yet be
fully assessed and safely redacted. These changes are local; deployment and
reprocessing are needed and outcomes can still depend on the rules and AI.
Validation: 309 targeted POC tests and four packaging tests passed. The VS Code
deployment staging folder was refreshed and all staged modules match the local
source. No deployment, reset, run, lease or live content change was made.

## Formula-workbook medical recheck fix - 16 Dec 2026

Read-only investigation of Word holds 652 and 661: source 114 contains a
group of three pictures with a VML fallback. The fallback includes embedded
base64-encoded ZIP drawing packages with additional picture copies and XML;
the current Word image extractor rejects the group before AI assessment.
Source 120 has an image with both an embedded image and a `cid:` external image
relationship. The extractor rejects that external relationship before image
assessment. A cached embedded image does not prove what the external target
would resolve to. See the later section above for the local CID-copy fix and
remaining grouped-drawing limitation. Neither source has been reprocessed.

At the user's request, the stale cloud lease was broken and verified unlocked
at approximately 17:48 UTC. The 17:21 invocation was aborted at 17:31 when
its worker channel shut down; later timer invocations failed at lock
acquisition. Before release, both controls were No, no unresolved document
audits or correlated working-copy issues were found, and no dynamic
destinations were tracked. The Function App was running; no reset, run,
audit or working-copy changes were made by the assistant.

Audits 620/621 show medical_person_association uncertainty without a named
subject or a model explanation. Local investigation found that document
evaluation skipped the dedicated medical-association recheck whenever formulas
were present or unverified. Email evaluation had the same formula-presence
skip for attachments.

Both entry points now call the existing eligible recheck independently of
formula presence. Its rule/uncertainty eligibility and source-grounded subject
and clinical-evidence checks are unchanged. Formula warnings and configured
formula policy, strict unverified-formula holds, sensitive-image holds,
person rules, retry cost and minimum-confidence accounting remain intact.
This does not turn an unresolved association into automatic clearance.

Validation: 133 document/email tests and four packaging tests passed; the
VS Code deployment staging folder was refreshed and both fixed modules match
their tested sources. New mocked-response regressions
reproduce the old skip and cover an unnamed subject cleared by recheck, a
listed medical subject sent for review, unresolved association retained,
sensitive image retained, strict formula hold retained, and an email workbook
attachment. The additional request contributes cost and confidence.
The change is local and requires deployment and reprocessing; no live app,
control, lease, audit or working-copy changes were made for this fix.

## Image assessment update - 16 Dec 2026

Read-only investigation, 16 Dec: the active Azure package completed deployment
at 14:53:40 UTC. Its extraction, queue, evaluation and image-assessment
modules match the current VS Code staging files. Screenshot audits 540-543
were created at 14:04-14:05 UTC, before deployment; their existing outcomes
are not rewritten. Source workbook items 157-159 have image/drawing package
components but no embedded-object, external-link or ActiveX components. This
does not establish their eventual post-deployment outcomes.

Separate operational issue: a Function invocation failed with AuditError at
16:02 UTC. Audit 615 remained pending with AI usage recorded when inspected;
subsequent invocations failed during lock acquisition and the infinite cloud
lease was locked.
Follow-up read-only investigation identified a numeric readback verification
bug: audit 615 version 4 stores cost 0.0077179910000000004, while the writer
normalises its expected value to 0.007717991 and compares with exact equality.
The difference is 8.67e-19; both are identical at the writer's declared
15-significant-digit precision. Replaying that observed readback with the
existing FakeGraph reproduces AuditError in record_ai_cost, leaving the item
pending before confidence or final outcome is recorded. The cost write itself
succeeded. Verification must normalise numeric readbacks as well as expected
values while retaining checks for real value changes.

The numeric readback fix now validates and normalises both cost and confidence
using the same existing 15-significant-digit policy as writes. The observed
failure is reproduced by a regression covering cost, confidence, a paid retry
and final completion; malformed numeric readbacks and real cost changes still
fail closed. Validation: 582 POC tests and four packaging tests passed; the
VS Code staging folder was refreshed.

The user set both controls to No, stopped the app and marked audit 615
Uncertain. Read-only verification confirmed both controls No, audit 615
Uncertain with its cost retained, and no unresolved document audits. Source
137 has one copy in AI To Review (list item 563), last modified at 16:01:59;
no copy was found in the other four working libraries. After Azure still
reported Running, the app was explicitly stopped and verified Stopped.
The user authorised deployment and stale-lock release, but no reset or rerun.
Deployment 3d8b4934-dc07-4d18-b633-f00767608e57 completed at 17:17:09 UTC;
Azure marks it active and successful, and all 34 staged files match its
package byte-for-byte. The CLI's subsequent host-status probe failed against
the stopped app; the deployment itself succeeded. The app remains Stopped.
After rechecking both controls No, audit 615 Uncertain and no unresolved
document audits, the stale lease was explicitly broken and verified
broken/unlocked. No audit, working copy or source data was changed by the
assistant; no reset, rerun or restart was initiated. The user can restart the
app and request reset before rerunning. The fix is deployed and regression
tested, but no post-fix live processing run has been performed.

Screenshot audits 597 and 598 are separate model-validation holds, not cost
or workbook-extraction failures. Audit 597 rejects an associated medical
subject outside the applicable list even after its targeted subject retry;
audit 598 retains a named candidate reported unresolved after person retry.
The active package at 14:53 includes both retry paths. Rejected response
details needed to establish a false positive for 597 are not retained, and
neither hold has been bypassed or reclassified.

Excel workbooks with supported embedded pictures now enter the same contextual
vision assessment used for Word instead of being held solely because they contain
images. This applies to every eligible workbook, including hidden worksheets,
and supported Word/Excel attachments in email (including nested messages).
The model sees document text and every extracted image together. Ordinary logos
and decorative images can be retained when confirmed nonsensitive; this clearance
does not bypass medical, person, folder-stop, formula, or audit-cost rules.
Sensitive, unreadable or uncertain images still prevent automatic release.

Excel text redaction requires image clearance bound to the exact assessed file
SHA-256 and verifies that image content, including original media bytes, remains
unchanged. Email attachment redaction likewise requires clearance bound to the
assessed MIME bytes and checks the images again after rebuilding the message.
Unassessed extraction/redaction entry points still reject images by default.
External workbook links, embedded objects, active content, unsupported drawings
(including charts), unsupported image encodings and existing size/image-count
limits remain guarded. This is not support for arbitrary document formats,
inline HTML images, or redaction of sensitive pixels inside Office pictures.

Code and regression tests were updated locally, and the staged changes were
subsequently deployed as noted above. Run 509's held outcomes have not been
changed. After resolving the separate operational issue, any authorised retry
must verify the actual outcomes.
Validation: 580 POC tests and 20 Function/packaging tests passed. Vision responses
are mocked in regression tests; run 509's actual workbook has not been reassessed.
Function host tests ran with Python 3.12 and the pinned azure-functions package
in a temporary session-only dependency directory, not the shared installation.

## Previous handover — 14 Dec 2026

Production-planning revision: revised Appendix B on PDF page 6, using the user's
expected mix of routine, clinical and historical records. The brief remains
four main pages, followed by source/copy Appendix A and planning Appendix B.
This is documentation/planning only: no further live processing, Azure settings,
rules or code deployments changed.

The measured 50-file audit window is prominently recorded as 18 min 37 sec
(1,117 sec; 22.34 sec/file), excluding upload/startup and subsequent human review.
500,000 files equal 10,000 logical groups of 50. The constant-rate sequential
reference is 129.3 calendar days at 24/7 operation, not a feasible single
POC Function invocation or a measured large-volume completion time.
The production proposal queues independent file jobs with bounded concurrency,
per-file idempotency/claims, checkpointed retries and paged/change-based discovery.
The existing global Blob lease prevents simply launching parallel POC batches.

Mixed-records starting budget is engineering judgement, not inferred rates:
60% Processed, 25% To Be Checked, 10% Uncertain, 5% Stopped. At 500,000 files:
300,000 / 125,000 / 50,000 / 25,000 respectively; central attention budget
175,000 (35%), with a provisional 30-45% attention allowance. This is separate
from the genuine measured 50-file figures and their nine expectation discrepancies.

The user requested a useful POC-versus-production comparison, not production
timings derived from today's POC. Replaced that earlier scaling table with an
independent, explicitly untested production design model:
- 10-20 seconds of per-file service work before quota waits: assumed AI 4-10s,
  Graph 5-8s and local work 1-2s. These are component budgets, not profiles.
- 20-50 in-flight queued file jobs at 70-85% effective worker-slot utilisation;
  versioned policy/reference caching and fewer duplicate Graph operations.
  Source/copy behaviour, audit durability and verification safeguards remain.
- Assumed 40-80 SharePoint resource units (RU) per file, including copy
  handoffs, metadata, audit writes and verification; not a measured cost.
- Model uses the larger of worker-time days and file-count x RU/file divided
  by 80% of the published daily per-app/per-tenant RU allowance. AI limits can
  constrain it further. No production service-time term uses the POC average.
- Microsoft defaults: 0-1,000 tenant licences / 1.2m RU/day gives about
  21-42 calendar days for 500k; 1,001-5,000 / 2.4m gives 10-21 days;
  5,001-15,000 / 3.6m gives 7-14 days. Actual licence tier, available quotas,
  per-file RU cost and production latency have NOT been verified.
- The illustrative production comparison therefore shows about 7-21 days for
  500,000 files with a 2.4-3.6m RU/day licensed tenant, and about 1-3 minutes
  per 50-file equivalent at sustained bulk throughput. The latter is not a
  promised isolated-batch latency. A small/demo tenant can still take weeks.
- At the illustrative production throughput, an assumed 1.2 AI calls/file
  needs about 20-60 model requests/minute plus sufficient token quota.
  Quota-aware scheduling/backoff is essential; adding workers or Graph
  request batching does not bypass the SharePoint resource-unit limits.

Capacity source (reviewed 14 Dec 2026):
https://learn.microsoft.com/en-us/sharepoint/dev/general-development/how-to-avoid-getting-throttled-or-blocked-in-sharepoint-online
The published limits are defaults and may change; capacity is not a guarantee.
These are engineering scenarios, not measured production performance,
statistical confidence intervals or a committed completion date. They exclude
bulk discovery/setup, separate OCR work, human approval and later reruns.
Larger files/lists, complex emails and shared quotas can exceed the ranges.
An assumed 5 minutes per held file gives roughly 14,600 reviewer-hours for
the central hold budget, not an observed review time. Actual tenant/model
capacity confirmation, profiling, load/pilot validation and fixes to demonstrated
redaction/routing gaps remain prerequisites before a production-date commitment.

Rebuilt both deliverables and independently checked the arithmetic, daily/minute
quota assumptions and retained measured/routing figures. PDF verified at six
pages, with Appendix A on page 5 and the revised comparison on page 6; page 6
visually checked for clipping/overlap. Word content, five explicit page breaks
and both diagrams verified; native Word pagination has not been rendered.

Live synthetic validation completed: the user changed the previously selected
isolated route to a deployed Function App test, explicitly authorising 50
fictional files and matching fictional reference people. All 50 unique files
were generated, their expected outcomes frozen, and their uploaded contents
verified in the user-created Main Server/Synthetic Test Examples folder.
Composition: 20 DOCX, 11 XLSX, 13 TXT, 5 PDF (one image-only), 1 RTF;
four files are inside Don't Share / Do Not Share stop-rule subfolders.
Eight fictional people were added, two per current/former staff/resident list;
created row IDs are recorded in the local test state for controlled cleanup.
No existing reference rows, rules, source files or deployed code were edited.

The user disabled processing during upload and confirmed readiness afterwards.
Azure still reported AzureWebJobs.run_test.Disabled=1; with separate explicit
permission this single flag was set to 0 and verified. REDACT_PROCESSING_ENABLED
remains true. One normal Start Test request was submitted; Reset remains No.
The run uses the actual deployed application, real Graph/Azure OpenAI and
SharePoint destinations, not local simulated storage. The hosting plan is Flex
Consumption. No other eligible documents or mailbox messages were present at
the pre-run scope checks. No email samples are included in this 50-document cohort.

Batch 14122026_1914 produced exactly one audit attempt per synthetic file
(audit IDs 185-234), with no other items in the same batch:
33 Success/Processed (66%), 7 To Be Checked (14%), 6 Uncertain (12%),
4 Stopped (8%); no Fail or Pending. Excluding stops: 33/46 processed (71.7%),
13/46 need checking/uncertainty attention (28.3%). These are measured results
for a deliberately designed synthetic challenge mix, not a production forecast.
The audit window was 19:14:49-19:33:26 UTC (18 min 37 sec), excluding upload/startup.
The test and reset controls were verified back at No/No afterwards.

Independent checks downloaded all 46 destination copies: all 50 audit routes
matched actual destinations/expected absence for stops; 50 source statuses
matched; all 46 working-copy correlations, Src_Filepath values and processing
notes were verified. All 50 source contents, names and locations were preserved.
Office assessed text was compared independently; only 19/50 source binary
hashes remained identical because SharePoint synchronised Office tracking
properties. This is not a layout/formula/fidelity or full-anonymisation guarantee.
No seeded names were found in the embedded properties of Processed outputs.
Rules/reference snapshots were unchanged during processing.

Only 41/50 met all predeclared routing/redaction expectations. Findings retained,
not fixed or rerun to improve the figures:
- Cases 41-44 all reached Processed but retained linked initials/joined-name
  aliases. Audit IDs 225-228; this confirms the existing alias feature gap.
  Their spaced full names were redacted; workflow Success is not privacy approval.
- Cases 25, 29, 30 and 31 were held Uncertain rather than the expected clinical
  To Be Checked route. Source-grounded quotation validation rejected the model's
  clinical or subject evidence. These failed closed; do not call them clinical
  content escaping review or claim a root cause beyond the recorded evidence.
- Case 34, a whole-service meeting note with an incidental former resident,
  processed instead of the expected To Be Checked route. The seeded name was
  redacted, but the primary-subject interpretation differed from the designed
  expectation. It needs policy/acceptance examples and investigation.
- RTF case 49 held pre-AI as unsupported. Image-only PDF case 50 held because the
  name could not be located in searchable text; OCR is not integrated.

Audit version histories cover the pre-AI state for all 50 files: 5 used zero AI
starts, 38 used one, 7 used two (52 starts total; 45 AI-assessed files; mean 1.16).
Processed: 32 used one, 1 used two. Checked: 5 used one, 2 used two.
Uncertain: 1 used zero, 1 used one, 4 used two. All 4 stops used zero.
Recorded configured-rate token estimate: US$0.267263922, no unknown-cost files;
not independently reconciled billing or an infrastructure/reviewer-cost estimate.

Persistent evidence in [Synthetic Test Evidence - 14 Dec 2026](./Synthetic%20Test%20Evidence%20-%2014%20Dec%202026) includes the frozen
manifest/inputs, created item/reference IDs, deployment observation, audit progress,
downloaded destination files, complete results.json and the
[50-row results CSV](./Synthetic%20Test%20Evidence%20-%2014%20Dec%202026/50-document%20test%20results.csv).
The stakeholder Word/PDF now use these genuine live results instead of the
hypothetical staffing example. Earlier six-item results remain a separate cohort.
PDF now verified as four brief pages plus Appendices A and B, with both diagrams retained;
Word has matching content, five explicit breaks and two diagrams, but native
Word pagination was not rendered. Leave synthetic rows/files in place for user
inspection; any cleanup must target the recorded test IDs, not real data.

17:06 update: the user reports that the latest correction has worked for every
file tested so far. This is user-reported test success, not independent
verification of deployment or proof of production completeness.

Initials/alias gap confirmed locally: a Word document containing a fictional
full name, its initials and its joined-name spelling redacted only the spaced
full name. The initials and joined spelling remained. The model may infer an
identity, but the redaction contract does not currently return arbitrary alias
spans. Existing contextual Word handling covers standalone first names, not
initials. Proposed extension: source-grounded, occurrence-specific alias
resolution, with ambiguity held rather than globally replacing initials.
No alias implementation or deployment has been made.

Stakeholder deliverables (overall POC; no alias implementation requested):
[PDF brief with appendix](./RedactIT%20POC%20Brief%20-%2014%20Dec%202026.pdf) and
[editable Word version](./RedactIT%20POC%20Brief%20-%2014%20Dec%202026.docx).
They include a modern flow/technology diagram, limitations, AI-request
frequency, routing ratios, assumptions, dependencies and indicative effort
beyond the POC. The PDF now has four brief pages plus two appendices; Word uses the same content
with explicit page breaks, but native Word pagination was not rendered.

17:42 revision: clarified Processed as completed configured automated checks
and any required name redaction/verification, with the output ready for the
organisation's release process, not authorised sharing or full anonymisation.
Replaced three compact hypothetical percentage splits with one explicitly
made-up staffing example: 600 Processed, 250 To Be Checked and 150 Uncertain
out of 1,000 non-stopped files; 400 need attention, not necessarily manual
redaction. The measured 17:16 audit snapshot below is unchanged.

Appendix A shows Main Server document and shared-mailbox sources staying in
place while working document copies / exported .eml files pass through
Processing, AI To Review and the selected destination. It distinguishes
unchanged source content from updated tracking properties: document Redaction
Processed Yes/No, Redaction Notes and Redaction Date; mailbox Redaction
Processing added at start and replaced by Redaction Processed only on the
successful completion path. Held emails retain the processing category.
Working copies carry Main Server ID + Src_Filepath for documents, or Source
Message ID with blank Src_Filepath for emails, plus per-stage Processing Notes.
Copy/verify/delete-prior-working-copy handoffs, the new redacted output in
Processing, direct pre-AI Uncertain routing, early stops and incomplete-handoff
reconciliation are distinguished. These diagrams were checked against current
local code; no Function App or live-data changes were made.

Read-only audit snapshot at 17:16 UTC: latest recorded batch 14122026_1639
contains six final audit outcomes (four documents, two emails): four Success,
one To Be Checked, zero Uncertain and one Stopped; no Fail or Pending.
Excluding the stopped item, the observed processing ratio is 4/5 (80%),
not a production forecast. Audit versions show one item with zero AI request
starts, four with one and one with two (six starts total). Histories include
the pre-AI state. Across 15 batches today there are 85 attempts: 28 Success,
20 To Be Checked, 23 Uncertain and 14 Stopped. These include repeated sources,
earlier defects and code revisions; neither they nor the latest tiny sample
establish a production ratio. Destination inventories were not independently
reconciled for this brief.

The earlier made-up staffing example was removed in favour of the measured
synthetic cohort on page 2. Appendix B now separately provides the user's
requested provisional production budget and capacity assumptions. Core completion is
an indicative 20-35 additional engineer-days, plus 6-13 for volume/queue readiness
before the stated scale ambitions, and 6-12 if OCR/format extensions are required;
these are not an agreed quote and exclude
organisational waiting time. Representative, human-labelled pilot validation,
label governance, recovery and scale testing remain acceptance dependencies.
At the earlier 17:42 brief revision, no live audits, items, leases or deployed
code had been changed for the brief; the subsequently authorised live test
and its operational timer/control changes are recorded above.

Latest correction: audits 177/178 versus earlier successful emails 165/166.
Both current emails contain a social-support plan, but their medical rechecks
used only its opening sentence identifying the resident as evidence. That
establishes the plan's subject, not clinical information. The recheck had
presupposed the initial medical flag and could not correct a false positive.
The same respective Message IDs do not prove historical MIME bytes were equal.
Audit 174's successful Word result did not establish whole-batch success.

The medical recheck now independently returns medical status and clinical
evidence before resolving association. Explicitly readable nonmedical content
can correct the initial flag; a listed person's name, social goals, loneliness
or generic safeguarding alone are not clinical evidence. Diagnoses, symptoms,
treatment, medication and tests within a support plan still count. A positive
listed-subject finding requires grounded subject and clinical quotations,
each at most 400 characters; both appear in audit notes as model reasoning.
Malformed or contradictory findings fail closed, and inconclusive results
retain the original hold. Unnamed/unrelated medical subjects still need no
quotation proving the absence of a connection. Other person, image, unreadable
content and routing safeguards are retained. Request cost and minimum
confidence accounting are unchanged.

Latest validation: 510 POC tests and 17 Function packaging/trigger tests passed.
The email regression forces an initial false positive and distinguishes a
social-only plan from the same plan with medication, including two-request
cost and minimum confidence. Focused cases check grounded clinical evidence,
400/401-character boundaries, malformed/contradictory status and preserved
former-person redaction/image findings. Pylance reports no diagnostics in the
changed production module. Sixteen fictional Azure OpenAI rechecks passed:
eight cases repeated twice, covering social plans, medication/diagnosis within
them, a former resident, an unnamed patient reported by staff, an unrelated
patient and an unresolved alias that remained held. No real email, document
or reference-list content was sent to AI for these checks. This is not a
guarantee of deterministic model interpretation.

At the previous handover, deployment staging had been refreshed for the user
to deploy and retest; the subsequent user-reported success is recorded above.
Existing live audits, items and leases were not changed by the assistant.
Before this correction, active package
59c4e12e-f50e-4441-b434-eb5a6e3400c1 matched the preceding staged identity fix.
Audit 168's batch worker started before that deployment completed; old-worker
overlap was plausible, not proven. The latest medical correction is not
included in that package.

Previous identity-retry correction and validation:

Audit 156 versus 162: 162 made two AI requests and failed because the identity
retry returned an invalid existing-person assessment. The existing-person
names shown in its audit are the valid first assessment preserved on error,
not the invalid second response. The historical offending value was not
retained, so it cannot be identified retrospectively. A read-only comparison
of active package 4bbaac32-6e8f-4076-8985-7f10a9beadbc found all 30 modules
identical to the preceding staged 159 fix; this does not prove which worker
executed the historical invocation.

The bounded pipeline retry now makes a focused name-resolution request rather
than reclassifying the entire item. Initial current-person, medical, image and
first-name findings are retained; PDF retries retain and assess the initial
transcription. Every candidate has a required object entry, preventing missing
or altered candidate echoes. Initial nonempty current-person fields and
uncertainty references are constrained to their applicable list names.
Empty current-person lists remain strictly validated at runtime. Malformed
or contradictory responses still hold, and no existing ambiguity is silently
discarded. Prompts distinguish identifying a reference person from establishing
an unrelated stranger's real-world identity.

A full Word regression also reproduced a false medical disagreement: the
baseline had not yet received the same exact-name safeguard as the successful
retry. Both now use guarded associations. A name-only retry cannot clear
medical uncertainty: the separate eligible medical recheck must resolve it.
Literal reference names are preserved deterministically, including when an
initial outside-list error masked an omitted literal match. Unsupported
initial claims outside the assessed candidates still hold. Sensitive images
and unresolved aliases remain held. All AI requests retain cost/confidence
accounting; the Word integration checks three-request cost and minimum score,
and confidence invalidation on a failed retry.

Validation: 507 POC tests and 17 Function packaging/trigger tests passed.
Pylance reports no diagnostics in the three changed production modules and
confirms all three baseline-helper callers are compatible. All 30 refreshed
staged modules match source; staging contains no .env file.
Earlier wider fictional live trials exposed
additional invented matches and hypothetical-alias holds during full
reclassification; those were not accepted as passing. Three focused live
name-only checks then passed. Final fictional Azure OpenAI tests passed all
eight cases: two unnamed/unrelated medical subjects continued, two current
and two former listed medical subjects retained review, three candidates
were all assessed in one response, and an unresolved alias remained held.
This is not a guarantee of deterministic model interpretation. No real
document/reference content was sent to AI for these checks, and no live
audits, working copies or leases were changed. The new fix requires another
deployment by the user; audit 162 has not been reprocessed.

Audit 153 versus 159: both use the same Message ID, but 153 succeeded and
159 ended Uncertain after one AI request. Audit 159 reported three former-person
reference names without exact content matches. A read-only download of the
current 19,665-byte MIME extracts 20,596 characters, no workbooks/formulas,
and no exact match for any of the three names. This does not independently
prove the historical email bytes or rule snapshot were identical.

The shared person recheck accepted outside-list names and selected incomplete
matches, but not the "model people without exact text match" error. It now
allows one recheck of those unsupported in-list candidates as well. The
baseline no longer treats those particular unsupported names, or an unsupported
primary subject, as proven matches. Actual exact matches remain protected,
and unresolved aliases, changed medical facts and other safety disagreements
still hold. Prompts distinguish names copied from reference lists from people
actually identified in content. Successful resolution adds a name-free
processing note; original candidate diagnostics remain only in the audit.

Validation: 503 POC tests and 17 Function packaging/trigger tests passed;
Pylance reports no run_poc.py diagnostics. All 30 refreshed staged modules
match source.
The actual current email, with a simulated initial response reproducing 159
and a simulated explicit exclusion recheck, reaches success locally with
minimum confidence 90 and no requested redaction. No real email/reference
content was sent to AI and no live records were changed by this replay.
Fictional live AI retries twice excluded copied names and twice preserved a
literal reference-person match for redaction. Unresolved fictional aliases
were held; their exact diagnostic wording varied, and two further checks
confirmed identity-specific holds. This is not a guarantee of deterministic
model output. The new matching correction requires another deployment,
following the user's existing choice to deploy staged changes themselves;
audit 159 remains unchanged and was not reprocessed.

Audit 150 and policy correction: its version history confirms two AI calls.
The second returned unnamed/not_associated but the local quotation guard
rejected it; the original returned quotation was not retained, so its precise
formatting failure cannot be reconstructed. The recheck now follows the
requested policy: an unnamed subject with no specific listed-person link
does not require a name-free verbatim quotation proving that absence. Its
audit note reports the negative association without copying unverified
evidence. Initial association uncertainty can also be rechecked when listed
names or a possible relevant person are present, rather than automatically
excluding such documents. An inconclusive recheck still retains the original
hold; unreadable content is not cleared.

Synthetic live testing exposed enclosing quotation marks around otherwise
exact evidence for named medical subjects. Those delimiters are now removed
when necessary, but exact source grounding, the subject's name, scope and
400-character limit remain required. Failures report the specific evidence
problem without copying medical text into the error. Initial prompts now
explicitly distinguish reporters from medical subjects and explain which
uncertainty scopes are valid.

Validation for this correction: 501 POC tests and 17 Function packaging/trigger
tests passed, with no Pylance diagnostics in run_poc.py. Eighteen live
Azure OpenAI rechecks using entirely fictional content and reference lists
passed across unrelated/unnamed, current/former listed, mixed-subject and
explicit unresolved-link cases. Final readable synthetic Word-image trials
included two successful complete classifications/rechecks and one malformed
medical uncertainty diagnostic correctly rejected before routing. A tiny
blank-image trial also correctly retained image uncertainty. These existing
invalid-output/image safeguards were not disabled to obtain a pass.
The real local Word file routed ready in all nine local simulated-response
cases (initial positive, guarded negative and uncertain; absent, paraphrased
or reporter-containing quotations), with minimum confidence 70 verified.
Those real-file AI responses were mocked: no real record or real reference
list was sent to Azure OpenAI. These corrections require a new deployment;
all 30 refreshed staged modules match source. The user explicitly chose
to leave this correction staged and deploy it themselves. No existing audit,
document, control or lease was changed; audit 150 was not reprocessed.

Audit 144 completed To Be Checked with one AI call, confidence 95, and no
medical-subject recheck or supporting subject quotation in its version
history. The SharePoint medical rule has required current/former staff and
resident association since 07:59:52 UTC; it was not changed during this run.
The newly active package b344b11b-77f7-48e3-978e-b8a892f45ca5 was uploaded
14:31:28 and its deployment state updated 14:31:35. All 30 packaged POC
modules match current local source, including the numeric and positive
medical-recheck fixes. However, the 14:32 batch executed on worker instance
0--ca3579b2-3de4-473d-9a2b-ca8b0b291040, which started at 14:31:20,
before that package upload. It finished at 14:34:16 and stopped at 14:34:24.
This lifecycle and the missing recheck point to an old-worker rollout overlap,
not evidence that the new medical recheck ran and confirmed a listed subject.
No runtime source-version marker exists to prove that worker's module hashes.
The actual source still has one image and no contextual-name candidates;
current source bytes differ from the root copy but extracted text length is
the same. No real content was sent to AI during this investigation.
Batch audit outcomes: 143/144 To Be Checked, 145 Stopped, 146-148 Success.
The invocation succeeded and the coordination lease is available/unlocked.
No live files, audits, controls or leases were changed for this investigation,
and no reprocessing was started. Audit 144's corrected routing is not yet
live-verified on a post-deployment worker.

Audit 142 failed with AuditError at 14:14:57 UTC, not the earlier email-stage
ResetError. Read-only SharePoint version history shows the first AI cost
0.005733527 and confidence 90, a person-match diagnostic, a recheck, and the
second cost persisted as 0.015731152 before confidence or outcome was written.
Adding the inferred second cost 0.009997625 with binary floats produces
0.015731151999999998. A regression reproduces AuditError at that second
cost's strict read-back verification when SharePoint stores 15 significant
digits. The historical inner exception is not available in Function telemetry.
The local writer now normalises both Number fields to 15 significant digits
before writing and verifying; verification still rejects genuinely changed
costs. Both the retry-cost and fractional-confidence round trips are covered.
Azure deployment state confirms the compared 12:31 package is active.
The preceding 12:00 package, without AI Confidence support, already added
retry costs as binary floats and used strict equality without numeric
normalisation. This cost-verification defect predates the confidence update.
Validation: 500 POC tests and 17 Function packaging/trigger tests passed;
Pylance reports no diagnostics in audit_log.py. At the end of that
investigation the fix was staged only; the later package comparison above
confirms deployment, not corrected live routing. No audit, working copy, control or lease was
changed during the audit 142 investigation.

The earlier retained lease was manually released only after the user
explicitly authorised the queued reset. The later failed run retained its
own lease; that new lease has not been released.

Audit 140 investigation: the live invocation failed with ResetError at
13:48:09 UTC after entering email processing, before any AI call. The email
has Redaction Processing category and one 19,665-byte Processing copy;
read-only current copy verification, mailbox MIME comparison and local
extraction passed. No AI To Review copy was found by search. Telemetry hid
the original exception, so the exact historical failure remains unknown.
Later timer invocations fail acquiring the retained cloud safety lock.
Local pre-AI email phases now persist progress and ResetError details in the
pending audit; failures still propagate without clearing the lock.

Audit 137 records a positive medical-review match, current-staff mentions,
and confidence 95, but no medical subject or association evidence. The
previous correction did not recheck initial positive claims. Supported local
text/email and cleared Word-image paths now recheck those claims, requiring
an exact quotation for a confirmed listed medical subject and recording it
in the audit. An unnamed subject can proceed only with a grounded subject
quotation and no listed-name fragment; an inconclusive recheck retains the
initial positive review. Image, formula and contextual-name safety holds
remain. A real-file local test with simulated AI responses changed the
positive-claim route from To Be Checked to ready; it was not a real model run.
No live audits, mailbox categories, locks or working copies were changed.
Validation passed 498 POC tests and 17 Function packaging/trigger tests;
Pylance reported no diagnostics in the changed production modules. All
30 generated staged modules match source. The Function SDK test remains
unavailable under local Python 3.15 because azure.functions is not installed.
The user chose to leave these changes staged and handle deployment.

The user added the writable Number column `AI Confidence` to Redaction Runs.
Local source requests a self-estimated 0–100 score for each production AI
classification and recheck, and records the minimum per item. It is not a
calibrated probability and does not change routing. A failed, invalid or
unscored request leaves the item score blank; the audit notes say why. Items
not sent to AI stay blank. The live column metadata was checked read-only;
audit 137 now confirms a live recorded score. Read-only comparison against
the latest package blob found the confidence-era audit writer, document
evaluator and Word-image classifier identical to source before the numeric
fix; run_poc.py and run_email.py differ from current local source. This is
not proof that all later staged recheck and email-diagnostic fixes are live.

Audit 131 document investigation: the supplied local Word file matches the
current Main Server source bytes; that does not prove which version or code
was used for the audit. Its medication incidents describe unnamed service
users; current staff are named in other roles. The sole image is a logo.
No actual model classification of this document was performed.

Locally, an exact listed-name guard could hold a negative medical association
even when the listed person only reported an incident. A guarded negative can
now be cleared by a separate model recheck only when it reports no association
and provides an exact subject quotation with no listed-name fragment. A Word
document whose image safety assessment passes can use the recheck with its
images included; unsafe or unreadable images still hold. The later positive
recheck correction described above extends this safeguard; it does not
reconstruct audit 131 or guarantee the model has identified all subjects. No real records were sent to
the model. Changes require deployment and live verification before relying on
them.

The user clarified that an unnamed medical subject without specific evidence
linking them to a listed person should proceed normally; the earlier role-only
guard was incorrect and has been removed. The model is instructed accordingly,
and an identity-only incomplete result without a listed-person candidate can
be rechecked. Specific unresolved evidence and genuinely unreadable content
can still hold; independent image-safety and other rules remain in force.

Earlier synthetic tests found a current resident's medical content could be
incorrectly marked not associated. Text, PDF and Word-image classification
still guard a negative association when an exact in-scope listed-person name
occurs in the assessed text. Text-only documents and emails can use an
additional cost-recorded model recheck; a verified listed subject routes to
review and an unnamed or unrelated subject can proceed if the recheck finds
no specific listed-person link and its safeguards pass.

After the policy correction, five synthetic cases repeated three times passed:
unnamed resident, unnamed medical subject, current-resident medical,
former-resident medical and unrelated medical. These small samples do not
establish model reliability or prove real items will pass. No real records
were sent to the model. Local validation passed 487 POC tests and 17 Function
packaging/trigger tests. The VS Code staging package was refreshed and all
30 source modules match; managed identity and the POC label-check bypass
remain set. No deployment or retry of audits 125, 128 and 129 was performed.

After the 1108 run, a routing bug was reproduced: an ambiguous current-person
assessment independently overrode a clear conditional medical association,
changing both "review" and "no association" outcomes to Uncertain. Local
document, PDF and email routes now rely on the configured medical rule and
its association assessment instead; genuine medical-association uncertainty
still holds. Medical prompts distinguish clinical information from social goals,
scheduling or generic wellbeing mentions alone, without assuming support
documents cannot contain medical information.

Conditional medical assessments now request structured uncertainty reasons
and a relevant listed person when known. Audit notes include those reasons and,
when medical status is undetermined, the association value. The model may
still return unknown, and its reasons are unverified inferences. A missing
medical explanation is explicitly recorded as `model_did_not_explain` without
changing the underlying decision; malformed or contradictory diagnostics
still hold. Up to five details are recorded with an omission notice. Restrict
audit access and agree retention. The changes do not reconstruct the missing
reasoning in audits 125, 128 and 129 or guarantee those items will pass.

An approved synthetic-only live model check initially failed four of eight
cases. After prompt and diagnostic changes, three of four cases passed through
the person-recheck path: social support, current-resident clinical information,
and former-staff redaction. The unrelated person's medical record still held
for incomplete person matching. Separate synthetic responses also wrongly
reported listed people absent from the document. These checks show that model
matching remains unreliable, not that the affected audits have been resolved.
Local validation passed 475 POC tests and 17 Function packaging/trigger tests;
the separate Function SDK test remains unavailable locally.

At that earlier point the VS Code staging folder had not been refreshed.

The user requested useful audit diagnostics after run 1047. Audit 119 held a
Word file because a model-reported rule-list person did not have an exact
assessed-text match, but did not record that person's name. Audit 123 held an
email because person matching was incomplete, without recording why. Audit
122 succeeded because its model assessment found no former-person match and
no listed-person medical association despite an undetermined medical status.
Those are model assessments, not proof. The two current source emails had
different subjects and attachment structures; current source content and lists
do not establish the historical model reasoning. No items were retried.

Local classifiers now request structured incomplete-matching diagnostics from
the same model response: short mention, possible active rule-list person and
reason category. The audit records these for incomplete matching, including
on a recheck. Invalid or missing diagnostics fail closed; an unknown person
can be null. Word-image and PDF exact-text disagreements also name the
rule-list person in the audit. Up to five incomplete-matching details are
recorded, with a truncation notice. These entries contain personal data and
are model inferences, not verified identities or training labels. Restrict
audit access and approve retention and any future fine-tuning use.
The change does not recreate missing reasons for audit 123 and does not change
the decision to hold incomplete matches. It has not been live-model tested or
deployed. Local validation: 467 POC tests and 17 Function packaging/trigger
tests passed; the separate Function SDK test remains unavailable locally.
The VS Code staging folder was refreshed and all 30 source modules match;
managed identity and the POC label-check bypass remain configured. Staging is
not deployment.

After the 112–117 investigation, local person matching was corrected across
text/email, Word-image and PDF classifiers. Exact current staff/resident names
returned in person-rule fields are removed only if they are absent from all
active person-rule sources; overlapping rule-list names remain actionable.
Separate current-person assessments and the four-list medical association are
preserved. When both initial and rechecked assessments say nonmedical, differing
current-person and medical-association assessments no longer cause a hold.
Other recheck disagreements now identify the affected assessment, without
adding document content. Prompts clarify that current and unrelated people
alone do not make former-person matching incomplete.

Incomplete person matching, unresolved aliases, relevant medical uncertainty,
and image safety checks still hold items. In particular, audit 116's recorded
incomplete assessment is not proven resolved by this change; audit 113's image
and audit 115's separate medical uncertainty remain unverified. These changes
were mock-tested, not tested with the live model or deployed. No held item
was retried. The POC suite passed 461 tests, and Function packaging/trigger
tests passed 17; the separate Function SDK test is unavailable on the local
Python 3.15 environment because azure.functions is not installed.
The VS Code deployment staging folder was refreshed after these changes; all
30 staged source modules match the local source, with managed identity and
the POC label-check bypass configured. Staging is not deployment.

The 10:25 run produced audits 112–117. Azure deployment history reports the
10:18:52–10:19:35 UTC deployment succeeded and is active; the active files
have not been byte-compared with staging. Audit 112 records the new POC
label-check bypass, confirming that this new code path was used in the run.

Read-only investigation of 113, 115, 116 and 117: 113 failed because the
model's person recheck did not assess every candidate; 116 reported incomplete
person matching; 117 reported disagreement between initial and recheck facts.
The diagnostics for all three contain only exact current staff/resident names
when compared with the lists at investigation time, and none is an exact
former-list match. List membership at run time and the exact missing or
disagreeing recheck fields were not recorded. The held Word copy for 113
contains one image and no exact former-list names in extracted text; this does
not prove image content is safe or that the file should be released.

Audit 115 found one former-resident match for redaction, but the model returned
an undetermined medical-record classification and the rule held the original
working copy without the requested redaction. Formula presence was recorded
as Yes. The audit does not record the model's medical association or why its
classification was undetermined, so the formula is not proven to be the
cause. The current medical rule is configured for current and former staff and
residents. The workbook's extracted text had one exact former-resident name;
simple term checks alone cannot prove it is not medical. No source, working
copy, audit or control was changed and no held item was retried.

The user explicitly chose, for the POC, not to check sensitivity-label
preservation or hold processing for label checks. Local settings now contain
`label_policy: {"skip_checks": true}`. Under that setting document and email
handoffs do not extract, verify or assign labels; audit notes state that label
preservation was not checked. Labels may be lost. SharePoint save/copy errors
are still surfaced, and a tenant-enforced requirement cannot be bypassed.
Use approved POC data only.

Local mock-tested success paths now move supported unchanged and redacted
documents and emails to Processed, update source document status or original
email category, and finish the audit. Required review outcomes remain reviews.
Partial failures still require reconciliation; no automatic recovery has been
added. The complete local POC suite passed 453 tests and the Function
packaging/trigger suite passed 17. The VS Code staging folder was refreshed
and all 30 staged source modules matched the current source; its settings use
managed identity and disable label checks. These changes have not been deployed,
live-tested or used to retry audits 107–111. Do not present them as verified
end-to-end processing.

After the 09:30 run, local source was changed so email/document audits leave
`Formulas present` blank when no workbook was inspected; an inspected workbook
without formulas remains No. The person-recheck prompt now distinguishes
current-list names from former matches and requests specific evidence for an
alias rather than treating a hypothetical one as sufficient. A recheck that
still returns an unresolved candidate is held, and the audit now names that
candidate. An ambiguous current-person assessment no longer holds a document
or email solely for that reason when the model explicitly reports it is not a
medical record. Other former-person, medical, image and stop safeguards still
apply. These changes have not been tested with the live model or deployed and
do not modify audits 107–111. The focused POC suite passed 218 tests and the
Function packaging/trigger suite passed 17.

The prior plan was to preserve labels and apply Public only when required.
The POC decision above explicitly removes label checks; it does not establish
the organisation's actual labelling requirements. A production workflow would
need verified preservation and any required assignment. No additional identity
or Azure settings were configured. Audit 109 remains pending; do not retry or
reconcile it without authorisation. The VS Code pre-deploy task rebuilds
staging from the local source.

Read-only investigation of the 09:30 run: Azure deployment history reports the
09:23:45–09:24:32 UTC deployment succeeded and is active; a byte-for-byte
comparison with staging has not been performed. Audits 107, 110 and 111 were
held because the model's person recheck returned an unresolved candidate.
The audit saves the original rejected candidates, not which recheck candidate
was uncertain. At investigation time every rejected candidate was an exact
current-list name and none was an exact former-list name; historical list
membership at run time is not proven. Audit 107 also reports an ambiguous
existing-person assessment, which independently causes a hold.

Audit 109 has no outcome because a redacted copy was saved but the workflow
left final verification and label handling pending. Read-only inventory found
its redacted copy in Processing and its original working copy in AI To Review.
The deployed runner had no label policy, so the code returned an
`awaiting_label_policy` status; final release is not completed by that path.
The accepted formula-risk notes do not prove the workbook is fully redacted.
The deployed formula behavior recorded `No` for emails with no workbook; the
local change leaves it blank.
No live data, controls or locks were modified in this investigation. Both
initiation controls read No.

GitHub work is parked at the user's request. The workspace is connected to the
initially empty GitHub repository. It was public at the last check; the user
requested it be made private, but its visibility has not been changed. No
commit or push was made. A
root `.gitignore` now excludes live settings, credentials, operational
notes, datasets and generated deployment snapshots while allowing the
application source and deployment tooling. Live `sharepoint-settings.json`
and VS Code settings are still required locally; a fresh checkout needs
environment-specific configuration. When work resumes, review all eligible
files for sensitive data and secrets and prepare safe configuration guidance
or templates before considering a commit or push. The included files have not
received a complete privacy and secret review and must not be assumed safe
to publish. Do not remove the excluded local files; the application may need
its local configuration.

At 09:24 UTC the user reported deploying the refreshed VS Code package.
The deployment completed successfully according to Azure deployment history.
The staging package was refreshed and its 30 source modules and managed
identity settings were checked against local sources before deployment.
Verify the active package before selecting the new medical
Review Condition, then arrange a controlled live test separately.

The user added the optional Yes/No Choice `Formulas present` to Redaction Runs.
Read-only inspection confirmed its choices are Yes and No and its default is
blank. The local code records Yes for detected workbook formulas, No after
inspection finds none, and leaves the field blank when inspection is incomplete.
Audit notes retain formula risks. This covers standalone workbooks and Excel
attachments in emails, including nested email extraction. Formula inspection
includes worksheet cells and common worksheet/table formula metadata; uncommon
workbook features are not a guarantee of complete formula detection.

With `excel.ignore_formulas=true`, available formula expressions and saved
results are included in model assessment. Missing, stale, recalculated or
unsupported content can still expose unredacted information; the user chose to
proceed with that risk rather than hold solely for unverified formulas. When a
name requiring redaction appears in a formula cell or its saved result, that
cell is converted to redacted text and no longer calculates. Other formula
structures and unsupported formats may still require review; MSG attachment
redaction and all workbook formula variants have not been verified. Other
person, medical, content and stop rules continue to apply.

The local changes passed 190 focused POC tests and 17 Function packaging/trigger
tests. The Function SDK tests are blocked because `azure.functions` is absent
and the only installed Python is 3.15, outside the pinned SDK's supported
range. No live model or end-to-end redaction, label and delivery test was run.
Do not retry or reconcile held items without separate authorisation.

The user requested medical-record review for current and former staff as well
as residents, and confirmed that the check remains limited to medical records
rather than all health details in ordinary documents. Local source now supports
the medical rule Review Condition choice `Current and former staff and residents`.
It supplies all four person lists for medical association; associated records
go to the configured review destination, unrelated records continue through
other rules, and unresolved associations are held. The resident-only choice
retains its prior meaning; blank or Always remains unconditional. Existing
former-person redaction rules are unchanged.

For either conditional medical scope, an undetermined medical-record
classification no longer causes a hold when the association assessment
confidently excludes every person in that scope. Ambiguous associations still
hold unless the model identifies the uncertainty as exclusively caused by
unverifiable formulas and the formula-ignore policy is enabled. That exception
does not prove complete redaction.

The new choice must be added to the SharePoint Review Condition column and
selected on the medical rule **after** the updated code is deployed. The
previously verified deployment does not recognise it and fails closed if it is
selected early. No SharePoint rule was changed for this enhancement.
The additional Function SDK tests could not run: the installed Python 3.15
is outside the pinned azure-functions 1.26.0 supported version range.
The VS Code staging package is generated from local sources by the pre-deploy
task. Azure reports the new deployment active; its files have not been compared.

The 13 Dec 13:54 UTC Azure deployment was verified against all 35 files in
the then-current staging folder. The 14 Dec person-recheck changes have not
been verified in the active Azure package or live-model tested. Audit 101 showed that
"outside reference lists" actually meant outside active person-rule lists:
the model had returned existing residents and staff in the former-person
rule-match field. The diagnostic now uses the more precise description.

On a recheck, the model must explicitly assess every rejected name against the
active person-rule lists, including possible aliases. Names confirmed not to
identify a rule-list person can be excluded from rule matches even if the
model repeats them in that field; unresolved candidates remain held. Exact
former-person checks, existing-person ambiguity, medical review, image and
other safety checks remain in force. The SharePoint rule choices still govern
whether a redacted file is processed or sent for review. These changes do not
reprocess audit 101 or reconcile audit 99. Final verification remains pending.
Read-only inspection on 14 Dec confirmed both former-person rules use
`Primary subject`, with `Processed` for a match and `To be Checked` for the
other destination. The medical rule uses `Current or former resident associated`
and `To be Checked`. The local changes passed Pylance syntax and
changed-signature checks; they have not been tested with a live model.

The 13:32 batch failed at 13:33:43 with an AuditError during email processing;
sanitised telemetry does not establish the underlying audit failure. Audit 99
remains pending with recorded AI cost, its correlated email copy is in AI To
Review, and the source email remains categorised Redaction Processing. The
user authorised lock recovery: the timer was already disabled, the original
invocation had ended, and no matching local Python processors were seen. The
test control was conditionally returned to No and the coordination lease was
broken and verified unlocked. Both controls are No; audit 99, the email and
working copy were not altered and still need reconciliation. No run restarted.

Local source now records rejected model person names in document and email audit
notes, including before a recheck, even when the recheck fails. Names are
bounded and may be truncated; earlier responses cannot be recovered. This
supersedes the former opt-in email-only diagnostic. It was deployed on
13 Dec, but not live tested at that time. Restrict audit access and agree retention.

Audit 89 reported an unlisted person in the model's rule-match field; the
existing-person assessment shown in the audit is separate and does not identify
the rejected name. Local processing now makes one AI recheck of that candidate,
including possible aliases. An unresolved, invalid or materially inconsistent
recheck remains held. The audit includes both request costs, or unknown cost
if the recheck cannot be accounted for. The original recheck was deployed on
13 Dec; it does not modify previous audit entries or retry held copies.

The VS Code deployment staging folder was refreshed after the person-recheck
change and verified against the source allowlist at that time, including
managed-identity settings. Package and trigger tests passed. It also includes
the local printer-settings, existing-person audit and medical Review Condition
changes below. The live Review Condition schema and values had not been
verified at that time. The VS Code pre-deploy task rebuilds this folder from
the then-current source.

Audit 85's held workbook contains a worksheet printer-settings binary. Local
redaction now removes recognised printer-settings parts and validated
references, while holding unknown binary content or unsafe references; printer
settings in output may change. A read-only in-memory check of the held copy
redacted one exact former-person name and opened the result with openpyxl;
formula exclusion was enabled. This does not prove complete redaction or Excel
print fidelity. The change is not deployed; no existing working copy, audit or
source file was changed, and no retry was started.

Local source supports the new Redaction Rules Review Condition choice. For a
medical Review rule, Current or former resident associated requests a model
assessment against both resident lists; associated cases go to the configured
review destination, uncertain cases are held, and non-associated cases continue
through other rules. Blank or Always preserves unconditional review. The user
has added the column, but its live schema and values were not verified here.
This change and the existing-person audit change below are not deployed or
live-model tested. Final verification and the Processed handoff remain incomplete.

Local source now requests explicit existing-staff and existing-resident matches
and ambiguous candidates for emails and documents. Matched names are written
to the audit, ambiguity is held, and existing former-person and medical
safeguards remain. This is not deployed or verified against the live model;
no processing, reset or deployment was started for this change.

At 20:14 on 11 December, with user approval and after checking that the timer
was disabled, both controls were No, and the coordination lease was unlocked,
the contextual-name and Excel-formula package was deployed with a remote
build. The deployed package's POC modules and Excel setting were compared
against the verified local package. Functions were indexed, the timer remained
disabled and the lease was unlocked. No run or reset was started.

The user chose contextual first-name handling for Word: deployed code requests
model assessment of standalone first-name occurrences alongside the existing
classification. It redacts them only when all are identified as the listed
person; mixed or uncertain cases are held. AI can misclassify references and
previously produced copies may still contain first names. It is not tested
live.

The user explicitly chose to ignore both XLSX formulas and cached results,
retain them unchanged in output, and accept that they may reveal sensitive
information. The deployed settings enable `excel.ignore_formulas`; ordinary text
is still assessed and redacted, and notes disclose the exclusion. This affects
top-level XLSX only and is not proof of safe sharing. It has not been tested
in a live run.
Formula results may change on recalculation after other cells are redacted.
Unrelated unsupported content can still be held. The attempt to read workbook
18 for formula-type inspection failed with HTTP 401; its formula types are
not known.

The email person-match diagnostic setting was absent at the latest read, so
the rejected model names in audit entries 80/81 were not retained. The model
response for audit 80 violated the permitted reference-list constraint; in
81 it returned a listed name without an exact extracted-text match. Do not
infer which names or causes were involved.

At 19:44 another batch completed document audit 75, then failed with AuditError
before processing Main Server item 16. A read-only execution of the audit
guard confirmed pending audit 74 blocked that item. With user approval the
timer was disabled and verified, audit 74 was conditionally marked Uncertain
with an interrupted-before-AI note, both initiation controls were verified No,
and the retained lease was broken and verified unlocked. No working copies,
emails or audits 51/52 were changed, and processing was not restarted.

Local batch code now checks unresolved document audit blockers before any
document or email processing. A known blocker returns a safe audit ID,
finishes the test control and releases the lease when successful; other
unexpected failures still retain it. Unit tests cover the blocker, lock release,
unrelated audits, and sanitization. With explicit user approval this change was
deployed at 19:51:41; active processing modules were compared to the fresh
package. Functions are indexed, the timer remains disabled, controls are No,
the lease is unlocked, and the audit guard for item 16 is clear. No live
processing or blocked-run test was started, and older audits 51/52 remain.

At 19:41:33, a VS Code deployment completed. A read-only comparison of the
active deployment against deploy-vscode confirmed that the Word-image module,
workbook extractor, queue, evaluation, Word redactor, email classifier and
requirements files match. This confirms those deployed files, not a successful
live run, reset or image assessment. The recovery steps below remain unverified
unless separately confirmed.

At 19:28 a batch started; audit 74 for Main Server item 16 remained pending
with AI request not started. The original invocation failed at 19:29 with
HTTP 503; sanitized telemetry does not identify the upstream service.
Subsequent timer invocations failed against the retained infinite lease.
Start Test was In Process and Reset No. With user approval the timer was
disabled and the app setting verified true; REDACT_PROCESSING_ENABLED remains
true. A read-only check found one correlated copy for item 16 in Processing
and none in the other four configured working libraries; dynamic libraries
were not inventoried. Audit 74, the copy, the control and the lock have not
been altered at that time. The later repair is recorded above; do not assume
the 503 was an image assessment.
The user approved assisted reset and a read-only mailbox permission request.
The preview counted two files in configured working/review libraries, but
the signed-in Graph token cannot read the mailbox (HTTP 403). Azure CLI's
request for delegated Mail.Read.Shared failed with AADSTS65002, so the reset
scope could not be fully verified. No audit, lock, control or reset change was
made. Older pending email audits 51 and 52 remain.

### Recovery instructions for the 19:28 run

These are the steps proposed to the user, not yet confirmed as performed or
successful. The 503 cause is still unknown; a reset does not fix that cause.

1. Keep the timer disabled. Confirm the original invocation has ended and
   other processing has stopped; the observed 19:28 invocation ended in
   failure and subsequent invocations failed against the lock.
2. Record audit 74 as Uncertain, preserving its source correlation: notes
   `Main Server list item ID: 16` followed by `Interrupted before AI request;
   HTTP 503.` Do not mark the attempt successful. Leave audits 51 and 52
   unchanged; they can still block a retry of the affected emails.
3. Set Start Test to No. After confirming the timer is disabled and no worker
   remains active, the user can release the specific retained lease:

   `az storage blob lease break --account-name demosbf07 --container-name redactit-coordination --blob-name processing.lock --auth-mode login`

   Verify the lock is no longer leased before continuing. Never break a lease
   while a run may still be active or assume these conditions for a later run.
4. Deploy the current source through VS Code's Azure pane, confirming that the
   `Prepare RedactIT deployment` task succeeds; cancel if it fails. The
   19:12 deployment was the old snapshot. Deployment does not clear audits.
5. After confirming the reset scope and permission to delete working copies,
   set Reset Redaction Process to Yes and enable the timer. Reset removes all
   in-scope working/review files and folders and RedactIT email categories,
   resets Main Server metadata, and retains originals and audit history. At
   the last preview there were two working/review files; mailbox scope could
   not be independently previewed. Do not assume those counts stay current.
6. Confirm Reset returns to No and the lock is released before requesting
   Start Test = Yes. Verify the resulting audit and deployment; stop on a new
   failure. Two older pending email audits may still prevent a full batch.

At 19:11–19:12 the user deployed through VS Code, but the workspace
azureFunctions.deploySubpath still pointed to the old
deploy-reference-path-20261211 snapshot. Read-only comparison of the active
deployment with the newer package confirmed the Word image module was absent
and key extraction, evaluation and email modules differed. The timer was
enabled when checked. No cloud settings or processing were changed.

The workspace now points to deploy-vscode and has a pre-deploy task that
rebuilds that managed staging folder from the current source, failing on
unexpected files. The staging folder and 17 builder/timer tests were verified
locally. Deployment through VS Code has not yet been tested live. Before
deploying, stop and reconcile any active processing; if the pre-deploy task
fails, cancel rather than proceeding with a stale package.

Historical: the earlier email processing had an opt-in person-match diagnostic:
REDACT_EMAIL_MATCH_DIAGNOSTICS=true records rejected or omitted names in the
SharePoint audit notes, not the held copy's notes. It does not change routing
or recover previous responses. It is off by default and has not been deployed.
Audit names are sensitive; restrict access and agree retention. Disabling the
setting does not remove existing notes.

Local Word processing now sends supported PNG/JPEG images and text for a
single AI assessment. Flagged, unreadable and uncertain images are held;
AI clearance is not proof of safety. If text is redacted, the assessment is
bound to the downloaded bytes and image assets are checked unchanged. Word
image redaction is not implemented. This code has not been deployed or
tested against a live document or model, and final release remains incomplete.

The local deploy-image-email-diagnostics-20261211 ZIP includes both changes
and supersedes the older workbook-only package. Its contents were checked
against the generated folder, with managed identity and without .env or
local.settings.json. Focused local tests passed: 156 POC tests and 15
Function builder/timer tests. The additional Function app test module could
not run because azure.functions is absent from the current interpreter.
The ZIP has not been deployed; the timer and live data were not touched.

The local rules engine supports structured actions and configurable Review
destinations, including tracked rule-selected libraries. It no longer reads the old If
Matched or If uncertain text columns. Indeterminate rule checks and uncertain
assessment outcomes use Uncertain. Documents and email working copies route
there when the verified handoff succeeds; some may be unredacted. An absent
copy or failed handoff remains in place or pending for reconciliation.
The medical Review rule can retain Matched Destination = To be Checked.
When redaction is required before review, email output remains pending in
Processing. Processed handoff, final verification and label preservation are
still incomplete. The new rules code has not been deployed.
Do not remove the old text columns while the old deployed code still needs
them; replace and verify it only after the interrupted run is reconciled.
The local deploy-choice-uncertain-20261211 folder and matching zip are a
limited test package for the structured-rule and Uncertain changes, not a
complete dynamic-library solution. Package contents, managed-identity settings,
and absence of .env were verified against source; 192 focused tests passed.
The current five active rules validated using delegated access with neither
legacy text field in the snapshot. No deployment or live test was performed.

The newer deploy-dynamic-review-20261211 folder and matching ZIP include the
local dynamic-library implementation; they supersede the earlier package.
The ZIP was checked against the generated directory, which uses managed
identity and excludes .env and local.settings.json. A focused local run passed
259 POC tests and 15 Function/package-builder tests. These are development
artifacts, not live verification or authorisation to deploy.

The user requests rule-named SharePoint document libraries, created when
missing and matching To be Checked, including columns and access. Local code
now attempts creation and verifies tracking columns, inherited access and
parser configuration, with a durable cloud registry. It is mock-tested only:
actual creation and the SharePoint REST parser endpoint remain unverified.
Extra writable template columns fail closed instead of being cloned.
Incomplete creation blocks subsequent processing and Reset and has no
automated recovery. Local runners, manual reset and reconciliation preview
fail closed while dynamic destinations are enabled. A safe manual
reconciliation procedure must be agreed before live testing. Graph list
creation documents Sites.Manage.All or Sites.ReadWrite.All application permission.
The Function identity has neither of those Graph roles; Sites.Selected is
present. The user supplied a Graph Explorer screenshot showing its previous
site grant as write and later reported its successful update to manage.
The user prefers investigating site-scoped access. SharePoint REST has a
separate Sites.Selected permission. With the user's approval, the user granted
that application role; a read-only role check verified it is assigned. The
CentralStorage site grant was updated to manage by the user. Updating an
existing site grant through Graph is documented as app-only and requires
Sites.FullControl.All on the separate administrative identity; delegated Graph
Explorer PATCH is not supported. A read-only directory check found no
user-managed administrative app with that role; it found only a Microsoft
developer-program sample-data application, whose authorization for this task
has not been established. Do not use it as an administrative identity. The
user subsequently identified the existing Redact POC app and explicitly
granted it Graph Sites.FullControl.All for the administrative operation; a
read-only check confirmed that grant. This is tenant-wide and should be removed
after the agreed administrative operation; the user chose to keep it until
the controlled test. The user reports that the approved
CentralStorage site-grant update returned a verified manage role for RedactIT.
The manage grant's sufficiency for creating and configuring libraries remains
untested.
The identity already has the broader Graph Files.ReadWrite.All role,
so adding a site-scoped permission alone would not limit its existing access.
The user reports that To be Checked inherits site permissions. Delegated reads
of the template library's SharePoint REST settings failed; do not assume parser
parity. Site-scoped manage plus the separate SharePoint Sites.Selected permission
is a possible approach, not yet proven to support the complete workflow.
Do not grant roles, create libraries, route sensitive items, or treat a
same-named existing library as safe without checking these prerequisites.
An additional read-only check found that both destination Choice columns
currently have allowTextEntry=false; their configured options must be expanded
or their schema deliberately changed before a rule can name an arbitrary new
library. No live column settings were changed.

Read-only checks on 11 December found the four new rule columns present and
Start Test still In Process; Reset Redaction Process was No. The app-wide
processing gate was true, but the per-function run_test disabled setting and
runtime disabled status were confirmed. Do not retry, reset, break the lease or deploy
until an authorised reconciliation plan accounts for the interrupted run.
No live changes were made during these checks.
The current five active rules pass the new local snapshot validation when read
using delegated identity. That does not verify the Function identity's access.

The user chose to include the contents of automatically created destination
libraries in Reset while retaining the libraries. Local cloud Reset uses the
durable registry to include them after rule changes and exclude Main Server
contents and untracked libraries. This expanded destructive scope is
mock-tested only, not live verified. The encoded registry limit is 6,000
characters; exceeding it fails explicitly. Do not delete contents of unrelated
or unverified libraries.

A subsequent delegated, read-only inventory found no correlated files in the
five existing working libraries and no working-copy reconciliation issues.
The audit list contained two pending email entries. A further delegated
mailbox metadata check was denied with HTTP 403; the source emails' states
remain unverified. The user granted their Azure CLI account Storage Blob Data
Reader on the redactit-coordination container. A read-only check then found
the processing.lock lease locked, leased and infinite. This does not establish
whether an execution is currently active or reconcile the pending emails.
The latest run_test request recorded in the subsequent two-hour Application
Insights query started at 15:08 UTC and failed; telemetry alone cannot prove
that no execution is active. No reset, retry, lease break or deployment was
performed.

An authorised read-only recheck at approximately 17:32 UTC on 11 December
still found the lease locked and infinite, Start Test In Process, Reset No,
two pending email audits (51 and 52, both marked AI request not started), and
the run_test function reported disabled. The
latest run_test request in the preceding 24 hours started at 15:08 UTC.
Telemetry does not prove that no execution is active; email source states
remain unverified. No controls, lease, audit entries or deployed code changed.
An additional read-only registry and working-library check found no tracked
dynamic libraries and zero files in the five fixed working libraries. Neither
pending audit has a corresponding working copy; they reference different
emails and each reports zero estimated cost and AI request not started.
Mailbox states remain unverified because delegated mailbox access previously
returned HTTP 403. Do not infer the original email categories or audit outcome.

Later on 11 December, the user reported timer failures. Read-only checks found
run_test enabled, Start Test Yes, Reset No and the infinite lease still
locked. Recent invocations failed, but their sanitized logs did not establish
the cause. With explicit user approval, run_test was disabled again and its
disabled runtime status verified. Start Test remains Yes, so enabling the timer
can trigger processing once the lease becomes available. Do not enable it,
break the lease, change the controls, reset or deploy until recovery is agreed.
The user subsequently reported deleting pending audit entries 51 and 52. A
read-only check confirmed neither is in the audit list and there are no
pending audits; run_test remains disabled, Start Test Yes, Reset No, and the
lease remains locked. Deletion did not establish the emails' mailbox states
or reconcile their prior processing. Check whether the entries can be
restored from the SharePoint recycle bin before deciding recovery actions.
The user restored both entries; a read-only check confirmed audit IDs 51 and
52 are pending again and both record that AI was not started. Mailbox states
still need verification before recovery.
The user reports that both corresponding emails exist and neither has any
categories. This is a user confirmation, not a delegated mailbox read.
With the user's approval, Start Test was conditionally changed from Yes to
No and read back as No; Reset remained No. The function was confirmed disabled
before the change. The restored pending audits and locked lease were untouched.
Read-only inspection of both pending notes found indicators of unsupported
email content. Do not treat either audit as a simple interrupted attempt or
mark it failed without reviewing the recorded reason and agreeing the outcome.
After the user restarted the Function App, run_test was enabled and Reset was
Yes while the lease remained locked; new timer failures occurred. With user
approval run_test was disabled, Reset changed to No, and both were verified.
The user confirmed other processing was stopped and approved breaking only
the lease. An Azure CLI attempt using the signed-in account and login-based
authentication was denied for insufficient data permissions; the lease was
not broken. No account keys or alternative credentials were used.
The user granted their signed-in account Storage Blob Data Contributor at
storage-account scope and explicitly accepted that broader scope after being
informed it covers every container. After propagation, the approved lease
break succeeded using login authentication; a read-only check verified the
lease is broken and unlocked and run_test remains disabled. Both controls
were last verified No. The two email audits remain pending for unsupported
content review; no reset, email change or deployment was performed. The
temporary account-wide contributor assignment should be removed when agreed.
After the user retried, a new run at approximately 18:10 UTC failed, left
Start Test In Process and retained a new infinite lease; subsequent timer
invocations failed. With user approval run_test was disabled and verified.
The fixed working libraries contained no files, the dynamic registry had no
entries, and two pending email audits remained. A read-only validation of
the current live rules using the previous deploy-reference-path package's
rules engine failed with unsupported_legacy_matched_action. This is a plausible
cause of the new run failure, not proof: the deployed function logs omit its
underlying exception and the files deployed at 17:40 were not verified.
Do not retry or merely break the new lease without reconciling and addressing
the incompatible rules/package.
With explicit user confirmation that other processing had stopped and
approval for this recovery, Start Test was conditionally returned to No and
the new lease broken and verified unlocked; run_test remained disabled.
The audits were not changed. A delegated read-only snapshot validated five
active rules against the newer structured-rule code and found zero active
rule-selected dynamic libraries. This does not verify managed-identity
permissions, the deployed code, or dynamic-library creation.
With explicit user approval, the deploy-dynamic-review-20261211 ZIP was
deployed with remote build while the timer was disabled. The deployment log
reported completion and successful build, and the functions were indexed with
run_test still disabled. The lease remained unlocked; no processing or reset
was intentionally started. A controlled test remains necessary to establish
whether the earlier run failure is resolved and to verify library provisioning.
The user confirmed all eligible documents and mailbox messages were fictional
and approved one full batch and associated AI charges. The updated Function
completed that batch on 11 December: six new audit entries recorded four
Uncertain, one To Be Checked and one Stopped, covering four documents and two
emails. The prior two pending email audits remain separate. The control
returned to No, the lease was verified unlocked, and the timer was disabled
afterward. No active rule selected a new library, so this run did not test
library creation, configuration parity or its required permissions. A completed
batch or review outcome is not approval to share.
After the user asked to analyse spreadsheet text without stopping at every
formula, local document assessment was changed to analyse readable workbook
text even when a formula result is unverifiable. Such workbooks remain
Uncertain unless a stricter Stop applies; the held copy can be unredacted.
Strict extraction remains in use for redaction verification and email
attachments. The change passed 274 focused POC tests and 15 Function tests,
but has not been deployed or live-tested.

## Discussion summary — 10 Dec 2026

Created `RedactIT - Solution and AI Flow Summary.pdf` for the user's upcoming
discussion. It explains the rules-first flow, exact-name regex checks, when
eligible content goes to AI, routing, email and PDF limitations, and the
distinction between the last verified deployment and the newer local PDF
package. The existing `RedactIT POC Brief - Visual Flow.docx` is an older
visual brief and contains historical status. No processing, deployment or
live-state check was performed for this summary.

## Email support work in progress — 10 Dec 2026

The later entries in this section supersede earlier status statements.

### Email eligibility and retry changes — 10 Dec 2026

The user clarified that a message in Redact Emails should be processed if it
has no category beginning with `redact`; unrelated categories do not exclude
it. Local discovery and the pre-processing category check now use a
case-insensitive `redact` prefix. Eligible messages can start a new attempt
despite prior correlated copies or audit outcomes. Each new attempt gets its
own audit reference and uniquely named working copy; old copies and audits
are retained. The old audits remain pending and require separate reconciliation.
The inventory accepts multiple correlated email copies, but its reconciliation
preview continues to report them for inspection. Malformed correlations and
audit data still stop processing; the normal stop and review rules still apply.
This change was tested locally with mocks and fictional emails, not live.
The current discovery still includes descendant folders, as before; whether
the clarification changes that scope is unresolved.

The deployment snapshot `Redact Function\deploy-email-retry-20261210` contains
the retry and prefix changes, and VS Code deploySubpath points to it. Its 31
files were checked against source, Python 3.12 syntax and managed-identity
settings; 93 tests passed against packaged modules, 289 POC tests and 12
package/trigger tests passed. A read-only live precheck found the two prior
HTML-failure emails eligible and their retry audit prechecks passing, with one
correlated copy each; both initiation controls were No. No retry or deployment
was performed by the assistant. Existing pending audit entries remain unchanged,
and completion, label verification and final release are still not implemented.

### Read-only check after skipped email test — 10 Dec 2026

With the user's permission, a read-only check found both earlier HTML-failure
emails still in configured mailbox folders, each with a pending audit and one
correlated copy in Processing. Neither had `Redaction Processing` or
`Redaction Processed` at the time of the check. The current batch source and
the limited HTML package skip emails with existing working copies; they do not
automatically retry pending items. Application Insights recorded a test run
finishing at 14:23 UTC, but its message does not provide per-item counts or
prove which package was deployed. The Function App was running, and both
initiation controls read `No`. No email content was opened, and no live data
was changed. The two items need a separately agreed safe reconciliation and
retry; do not use the broad reset just to clear them.

The user reported two email audit entries showing HTML extraction incomplete;
the screenshot showed both pending and AI not started. The user requested HTML
email and nested email processing up to five embedded messages beneath the
original, with PDF (including scans), Word, Excel, text, images and attached
emails; ZIP and video may be excluded. Required redactions must follow the
rules. The user accepted replacing a sensitive image with redacted extracted
text, losing the picture.

Local source now extracts simple HTML bodies and plain-text alternatives for
assessment, including HTML text and attributes. It holds HTML containing
images, active content or external resources. Tests verify the existing
five-embedded-email limit. This is partial work only: HTML/multipart email
redaction, PDF and image attachment assessment/redaction, comprehensive Word,
Excel and MSG attachment handling, and safe rebuilding of nested emails remain
unfinished. At that point the local change had not been packaged, deployed or tested live;
do not describe it as the complete requested capability. Existing pending
audits and working copies require reconciliation before a retry; do not reset
or delete them without discussion. The local POC suite passed 275 tests and
the Function package/mocked timer suite passed 12 tests. The full Function
test discovery could not import `test_function_app` because the local Python
environment lacks `azure.functions`; no dependency was installed.

### Further local email work — 10 Dec 2026

The user asked for email handling to be resolved for testing. Local source now
supports redacting exact names in supported HTML and multipart bodies, nested
`.eml` messages (five embedded levels beneath the original), and supported
TXT, DOCX and XLSX attachments. Attached `.msg` files and their HTML can be
assessed within the same depth limit, but `.msg` redaction is not implemented.
Attachment headers are included in assessment; names in headers or filenames
are held rather than rewritten. Items with an uncertain assessment return to
Processing; review outcomes still follow their configured review path. A
no-redaction candidate awaiting final verification also returns to Processing.

PDF/image attachment assessment and redaction, embedded HTML images, complete
email finalisation, source-label preservation, conditional Public assignment,
and completed mailbox categorisation remain outstanding. HTML with images,
external resources or active content is held. Do not present this as complete
or production-ready; output verification checks selected names, not all
possible variants. At that point no new package, deployment or live test was performed.
285 POC tests and 12 package/mocked timer tests passed; the email rebuild has
only been tested with local fictional data and mocks.

The user explicitly requested a limited HTML/text email test package before
the remaining work is complete. `Redact Function\deploy-email-html-20261210`
was built from the current source, verified against all 31 package files,
checked for Python 3.12 syntax and absence of `.env` files, and exercised
locally with a fictional HTML/text email; no network request was made for
that test. VS Code's deployment subpath now selects this snapshot. It also
includes the local PDF POC and changes to mailbox processing categories and
reset behaviour. No deployment, live-state check, reconciliation or live run
was performed. An enabled timer with Start Test at Yes can process all eligible
configured documents and emails. Existing pending email audits and working
copies need separately agreed reconciliation; reset is destructive and must
not be performed merely to clear the test.

## Email outcomes and categories — 10 Dec 2026

The user clarified the target: the original email stays in Inbox/Redact Emails;
after the rules and required verification complete, categorise the original
`Redaction Processed` and move its verified `.eml` working output to the
SharePoint Processed library. If processing cannot complete, the original
should be categorised `Redaction Processing` and an attempted working copy
remain in Processing. Rule-required stops and reviews must not be treated as
successful completion. Preserve an existing sensitivity label; apply Public
only when a label is required and no existing label must be preserved.

Local source now attempts to mark an original `Redaction Processing` before
content processing, verifies the category and message version, excludes both
redaction categories from subsequent discovery, and removes both during reset
while retaining unrelated categories. These changes are mock-tested only:
279 POC tests and 12 package/mocked timer tests passed. Graph's message-update
documentation does not explicitly guarantee If-Match; stale-version rejection
was previously checked on one fictional draft but does not prove all races are
safe. A category update failure stops processing and requires reconciliation.

This is not the completed requested flow: email success finalisation and
moving the verified `.eml` to Processed, the transition to `Redaction
Processed`, source-email label verification/preservation and conditional
Public assignment are not implemented; existing stop/review routing can use
other holding libraries. HTML/multipart and image/PDF attachment redaction
also remain incomplete. No deployment, live email update or live-state check
was performed. Existing pending audits and copies require reconciliation.
Microsoft's documentation states that `assignSensitivityLabel` is metered
and managed identities cannot call metered APIs. It also limits label
extraction to supported extensions without establishing `.eml` support.
The source-email and `.eml` label approach and an appropriately authorised
identity therefore need to be established before claiming label-safe release.

## Current handover — 7 Dec 2026

**The live system state below was last verified on 4 Dec 2026 at 21:08 UTC.
This section and section 8 supersede older dated status statements below.**
The other sections contain historical investigation notes; statements such as
"not deployed" or "not integrated" describe earlier points in time, not
necessarily the current system.

- Do not start a run, reset, deployment or scale redesign without discussing
  it with the user.
- RedactIT is a development Azure Function App in resource group Demos, UK
  South, Linux Python 3.12 Flex Consumption. The one-minute timer is enabled
  (`REDACT_PROCESSING_ENABLED=true`); both SharePoint controls were `No` and
  the coordination lease was unlocked at the latest read-only check.
- A failed deployment pointed VS Code at `Redact Function` rather than a
  generated package, causing `ModuleNotFoundError: No module named 'audit_log'`.
  The VS Code deploy path now points at `Redact Function\deploy-current-20261204`,
  generated from the latest source. The user deployed it; subsequent live
  reset and test runs completed. Generated deployment folders are snapshots,
  so rebuild and update the deploy path after changing source. A deployment
  with Start Test set to Yes can start processing automatically.
- The latest fictional run, `04122026_2059`, completed around 21:02 UTC:
  seven documents and three emails produced six To Be Checked, three Uncertain,
  and one Stopped audit outcomes. Five documents, including both XLSX files,
  went to To Be Checked; the PDF was held Uncertain because PDF extraction is
  unsupported; a TXT in a stopped folder was Stopped without an AI call.
  The three email outcomes were one To Be Checked and two Uncertain. The
  two workbooks' audit notes report identified names redacted, but this is not
  independent proof of complete redaction or source-label preservation.
- At the same read-only check, all seven source documents were marked `No`;
  there were ten audit entries, six files in To Be Checked and three in
  Uncertain, with none in Processing, Processed or AI To Review. Working
  libraries also contained subfolders. `No` means attempted/held/stopped,
  not eligible for a new run; only `not yet` documents are selected.
- A reset finished around 20:58 UTC, before that test. The new reset code is
  deployed and aims to delete working subfolders, but their removal from a
  populated library has not been independently verified. Reset is destructive:
  it deletes all files and subfolders in the five working libraries, including
  current review copies and unrelated files, resets Main Server tracking
  metadata and scoped email categories, and retains audit entries. The user
  previously deleted older test audit entries; do not assume they can be
  recovered from Redaction Runs.
- The latest test invoked AI for eight of the ten items. Eligible content is
  generally sent to AI whenever content rules are active; this is not yet a
  selective-AI design. The screen's cost figures are estimated AI-token costs,
  not total Azure spend. The invocation lasted approximately 193 seconds;
  that small fictional sample does not establish production throughput.
- **Important future scale requirement:** initial 500,000 files, later
  3 million. The current sequential runner, whole-audit scans and recovery
  model are not validated for either volume. Plan queue-based, bounded
  concurrency, durable per-item state, idempotency, throttling and recovery;
  agree measurable throughput, cost and review-capacity targets and validate
  with representative tests before any large migration.
- Latest decision, 7 December: the user confirmed PDF handling is needed and
  should be prioritised, superseding the earlier pause pending volume checks.
  PDF redaction must apply all applicable approved rules and retain searchable,
  selectable text. The user later accepted a text-only rebuilt PDF (layout and
  images not preserved) for the POC, and PDF support is now implemented in
  source and packaged in deploy-pdf-20261207 — see the later 7 December
  implementation entry. Scanned/image-only coverage relies on the model's
  reading; no live PDF pipeline run has occurred yet.
- Other major outstanding work: selective AI without unsafe keyword-only
  clearance; broader workbook/formula and email/attachment support;
  successful-candidate finalisation to Processed; label preservation,
  conditional assignment and end-to-end verification; restart/reconciliation;
  business and information-governance approval. Unsupported or uncertain
  content must remain held.
- On 7 December, a code review confirmed the current PDF behavior:
  `extract_content.py` does not parse PDFs, so PDF prechecks fail closed and
  route them to Uncertain; `redact_working_copy.py` only supports TXT, DOCX
  and XLSX, so PDF redaction is unavailable. No PDF libraries or OCR
  dependencies are listed in `requirements-poc.txt`.
- The user clarified the next deliverable is a plan, not implementation: apply
  all applicable approved rules to PDFs, not only generic PII detection. This
  includes rule-specified former resident/staff names and any other configured
  redaction targets; whole-document stop/hold rules should withhold the item,
  not be converted into text redactions. For redactions, the removed data must
  not be recoverable or visible afterwards. Keep unsupported or unverified
  PDFs held; decide searchable/scanned coverage, extraction, sanitization and
  verification before enabling PDF processing.
- The 7 December transcript review found PDFs explicitly listed alongside
  spreadsheets and Word documents as expected file types (around 24:31-24:40).
  It also says some resident-related documents may be scanned (around 10:07),
  but does not confirm that these scans are PDFs or whether PDFs are
  text-searchable versus image-only. The user asked to hold PDF implementation
  for now; no PDF behavior or processing has been changed.
- The user has now confirmed PDFs are in scope and asked to resume reviewing
  their handling as text found in PDFs. This review is scoped to extractable
  PDF text; image-only/scanned PDF OCR remains out of scope and must stay held
  unless separately agreed. No implementation has started.
- A 7 December web review found PyMuPDF's documented redaction workflow uses
  redaction annotations followed by `Page.apply_redactions()`; the docs state
  intersecting text is physically removed when saved with a suitable garbage
  option. The default image mode also modifies pixels where redaction areas
  overlap images, so image-bearing pages need explicit handling and tests.
  PyMuPDF is offered under AGPLv3 or a commercial license; licensing must be
  reviewed before adding it to this internal Function project. No PDF engine
  has been selected and PDFs remain held.
- The user asked about an option without a paid PDF-library license. Apache
  PDFBox is an Apache-2.0 Java library with text extraction and page rendering;
  no ready-made high-level redaction workflow was identified in the official
  material reviewed. An initially considered image-only output approach was
  superseded when the user required searchable/selectable output, and must not
  be treated as an acceptable design. The pure-Python `pdf-redactor` project
  documents coverage and glyph-mapping limitations, so it is not selected for
  sensitive release processing. No library or implementation is approved.
- The user requires redacted PDFs to remain searchable/selectable. A custom
  Apache PDFBox route could preserve text without a paid SDK, but it is Java
  and no ready-made high-confidence redaction API was confirmed in the official
  material reviewed. A small third-party PDFBox redactor claims Apache-2.0 and
  text-preserving removal, but its repository has very low adoption and no
  LICENSE file was found at the checked path; it is not approved for sensitive
  processing without license verification, code audit and independent tests.
  No engine was selected.
- Earlier on 7 December, the user paused PDF work pending volume checks and
  considered separate-folder routing. That pause was superseded by the later
  decision to prioritise PDF handling; no separate-folder rule was agreed.
- The user suggested PDF-to-DOCX conversion, applying the rules in Word format,
  then exporting a new PDF. This is a possible approach, not an approved or
  tested solution. Microsoft says PDF-to-Word conversion can change layout,
  miss elements or turn graphics-heavy pages into non-editable images. A safe
  evaluation must check for lost content and sensitive text in images, verify
  that redactions are irreversible and output remains searchable, and hold
  files that cannot be handled reliably. Scanned/image-only OCR remains
  unagreed. Existing DOCX redaction does not itself establish safety for
  converted PDFs. The `pdf2docx` repository is MIT-licensed but uses PyMuPDF,
  whose separate licence must be assessed, and Artifex says it no longer
  actively maintains `pdf2docx`. Microsoft does not recommend or support
  unattended server-side Office automation generally. No converter, deployment
  or dependency has been selected.
- Later on 7 December, the user asked to try extracting PDF text, applying the
  rules and creating a new PDF from the redacted text, with code notes so the
  method can be reconsidered. This text-rebuild approach differs from preserving
  the original PDF layout and can omit images, graphics and document structure.
  When asked, the user chose to preserve the original layout and non-text
  content and investigate a different method. Therefore do not implement a
  lossy text-only rebuild. Searchability and rule-driven stop/hold behaviour
  still apply; OCR remains unagreed. No PDF method has been implemented or
  verified.
- The user selected the permissively licensed PDFBox route for investigation
  and a fictional-data prototype. On further inspection, the previously noted
  community redactor's README and build metadata state Apache-2.0, but its Java
  source files carry an all-rights-reserved notice. This conflicting licence
  information needs clarification from the rights holder; do not copy, use or
  distribute that code as an approved dependency. Another Apache-2.0 PDFBox
  prototype documents important unfinished areas, including images, form
  fields, rotation and nested structures; it is not a safe drop-in solution.
  Java, Maven and Gradle were not found on PATH here, and `java -version`
  failed. No PDF engine was installed, no fictional PDF prototype was run,
  and no live workflow or files were changed. Java availability and the Azure
  Python Function deployment model need resolving before integration.
- The user suggested sending whole PDFs to Azure OpenAI to extract text,
  including text in images. Microsoft documents PDF input for vision-capable
  Responses API models, with extracted text and page images in context.
  Microsoft's Responses API documentation lists the POC's GPT-4o 2024-11-20
  model and UK South, and describes GPT-4o as vision-capable; an actual PDF
  request through this deployment has not been tested. Neither vision-model transcription
  nor OCR guarantees complete or correct extraction, and generating a new PDF
  from extracted text can lose more than layout, including graphics and
  document structure. Azure Document Intelligence Read is another OCR option
  providing word coordinates and confidence, but OCR is not redaction and a
  searchable scan can still contain sensitive pixels. This is an option for
  investigation, not approved OCR coverage or an implemented solution.
  Check data handling, governance, limits, costs and fictional-document accuracy
  before considering it, and keep unverified PDFs held.
- On 7 December the user approved a fictional PDF extraction test using the
  existing Azure OpenAI deployment. `Redact POC\pdf_ai_diagnostic.py` generates
  two pages in memory, one with selectable text and one containing only an
  image of text; it sends that fixture inline with `store=false` and compares
  the model's page-by-page transcription against known phrases. The live
  request returned `gpt-4o` and recovered all six expected phrases on the
  correct pages, using 564 input and 64 output tokens. This is one simple
  fixture, not evidence that all PDF text or images can be reliably extracted
  or that redaction is safe. Four focused diagnostic tests passed. The script
  is isolated from the deployed Function and does not apply rules, redact, or
  produce a shareable PDF; PDF holds remain unchanged. No real data was sent.
- The user clarified they want actual PDF capability in the Function code, not
  a deployed fictional-only diagnostic, and will deploy the package themselves.
  The diagnostic-only Function edits started during this discussion were
  removed; no deployment or PDF workflow change was made. AI extraction still
  needs an approved, verified way to remove matching content from a PDF while
  retaining the required layout and non-text content.
- The user described the intended flow: apply the usual deterministic rules,
  use GPT-4o to extract PDF content when redaction is needed, apply the rules
  and save a new PDF. The user then confirmed a text-only rebuilt PDF is
  acceptable for the POC because no approved engine preserves layout, and
  clarified there must be no blanket review hold: PDF routing must follow the
  configured rules exactly as for other formats.
- On 7 December, PDF support was implemented in the POC source and included in
  a fresh deployment package (deploy-pdf-20261207; the VS Code deploy path now
  points at it). Implementation: new `pdf_document.py` (method notes in its
  docstring) with `classify_pdf` (one store=false GPT-4o request transcribing
  the whole PDF, including image text, and returning the standard rule facts;
  exact reference-name checks run on the transcription and disagreements are
  held) and `build_redacted_pdf` (redacts the transcription, rebuilds a
  text-only PDF via reportlab, re-extracts with pypdf and verifies the
  redacted text matches with no listed names). `queue_ai_document` now queues
  PDFs for AI instead of holding them (deterministic name stops run on the
  transcription at evaluation); `evaluate_staged_document` branches to
  `classify_pdf` and carries the transcription in memory;
  `prepare_redacted_document` builds the rebuilt PDF; redacted to_be_checked
  PDFs route through the existing review handoff (extended to .pdf alongside
  .docx/.xlsx). `run_poc.classify` validation was refactored into a shared
  `validate_facts`. Dependencies pypdf and reportlab were added to
  requirements-poc.txt and the Function requirements. 270 POC tests and 12
  Function tests pass, including new PDF unit and pipeline tests. Limits:
  original layout/images are not preserved in redacted output; AI
  transcription is not proven complete; PDFs inside emails remain held;
  scanned-PDF coverage relies on the model's reading and has only been
  live-tested on one fictional fixture; no live PDF pipeline run has occurred.
  The user will deploy the package themselves.
- Label instruction: leave labels alone if none is required; if a label is
  required, use the development Public label only where approved. Do not
  overwrite or downgrade an existing label. Source-label preservation and
  required assignment are not implemented; review outcomes are not approval
  to share. Managed identity cannot call the documented metered label-
  assignment API. Avoid label-extraction calls on Main Server originals
  without resolving their possible metadata changes.
- Keep original file contents and mailbox messages intact. Current tenant-wide
  Graph file and mail permissions are broader than the configured paths;
  resolve security, retention, privacy and approval requirements before real
  data. The local processors do not honour the cloud lease; do not run them
  concurrently with the Function. The historical visual Word brief predates
  the latest test and is not the authoritative current status.

## 1. Purpose

Leonard Cheshire is selling some Scottish services to Swanton. Data from the "filer" (~100,000 folders, ~500,000 files; assumed to be COLFP02, to verify) and emails may need to be shared. The goal is a **rules-first process** that decides what can be shared, redacts former people's names where allowed, sends doubtful items to humans, and uses AI only where context is needed.

Everything is a draft/POC. No real data has been processed. Business and information-governance approval of the rules (and a DPIA for any AI use) is still needed.

**Important deferred requirement — scale:** The POC must be developed and
validated for an initial volume of 500,000 files, with a later requirement to
handle 3 million files. The current sequential runner is not validated for
either volume. Do not start the scale redesign yet. Before a large migration,
design and test controlled parallel processing, durable per-item checkpoints
and safe retries, throttling, progress and cost reporting, and manageable
human review. Preserve originals, auditability, redaction and label checks.
Agree throughput and completion-time targets and verify them with representative
load tests and a live pilot; do not assume the eventual targets are met.

Background documents: `Swanton migration approach.txt` (planning), `Scotland Data Review.vtt` (meeting transcript).

## 2. How the process works (design)

1. **Rules live in SharePoint** (list "Redaction Rules"), so the business can edit supported rules without code changes. The local runner reads rules and reference lists once at the start of a run and records the values and hash; edits after a particular list has been read apply on the next run. Lists are read sequentially, not in an atomic SharePoint transaction, so concurrent changes during snapshot collection could produce a mixed snapshot.
2. **Stage 1: folder stop rules** (Redaction Process Applies = No), in priority order. A match stops the file and nothing in it is opened.
   - P1 Folders Marked Don't Share: exact folder name "Don't Share" or "Do Not Share". Applies to the folder and **all** its child folders and files (not the parent).
   - P2 Closed Services: folder name matches the Closed Services list.
3. **Stage 2: file/content rules** (= Yes), in priority order, on content facts (medical record? which people mentioned? who is it primarily about?):
   - P3 Sensitive Medical Records: move to To Be Checked.
   - P4 Former Residents: name on list. If primarily about them, redact the name; otherwise redact and send to To Be Checked.
   - P5 Former Staff: same logic as P4.
4. **Prototype outcomes** (most severe wins): `do_not_share` > `uncertain` > `to_be_checked` > `ready_after_redaction` > `ready`. These are decisions on supplied facts, not evidence that redaction or sharing has happened. `ready_after_redaction` is not shareable until redaction and its validation have actually succeeded.
5. **Source and working copies:** Main Server is the original store; do not change original file content. `not yet` means waiting for a run; Yes means successful; No means attempted but stopped, failed or sent for review. The proposed workflow copies eligible files to Processing. Where contextual AI assessment is required, the user confirmed AI To Review is a queue before assessment, after which the working copy is routed according to the outcome; it is not automatic approval. A copy stopped by a content rule must return to Processing with its reason in Processing Notes. Where needed, redact the copy; place successful validated output in Processed. The transfer must take the validated output from Processed, not the original. Update source notes and date for each attempted item. Do not duplicate an unresolved review copy on later runs. End-to-end routing is not implemented.
6. **Intended safety requirement:** unknown or invalid rules, missing lists, unreadable content, incomplete extraction, or an email deeper than the cap must stop or remain unshared. The local runner validates its supported rules and holds identified extraction gaps, but its extraction coverage and AI decisions are not proven complete and it is not a production safety control.
7. Intended: route working copies requiring review or a hold to **To Be Checked**, **Uncertain**, or another agreed destination, not move the originals. Precheck extraction holds and AI stop/uncertain/review outcomes without pending redaction have mock-tested routes; other outcomes and email routing remain outstanding.
8. The local runner records a rule trail, snapshot and hash in a local JSON report. The SharePoint audit writer is used by document staging and the precheck hold path; end-to-end document and mailbox audit integration remains outstanding. Access controls and retention still need agreement.

## 3. SharePoint locations (site: CentralStorage)

Site: https://f6gdcllf0r.sharepoint.com/sites/CentralStorage

| Item | Type | Columns used |
|---|---|---|
| Redaction Rules | List | Rule Name, Description, Priority, Redaction Process Applies, Applies to, Check Type, Check Value or Source, If Matched, If uncertain, Active |
| Former Residents | List | Fullname, Leave Date, DOB |
| Former Staff | List | Full Name, Old Email, Leave Date |
| Closed Services | List | Service, Date Closed |
| Main Server | Library | Name, Redaction Processed, Redaction Notes, Redaction Date |
| Processing | Library | Name, Processing Notes, Main Server ID |
| Processed | Library | Name, Processing Notes, Main Server ID |
| To Be Checked | Library | Name, Processing Notes, Main Server ID |
| AI To Review | Library | Name, Processing Notes, Main Server ID |
| Uncertain | Library | Name, Processing Notes, Main Server ID |
| Redaction Runs | List | Run Reference, Outcome, Processing Notes, Filename, Message ID |

Locations and column display names are in `Redact POC\sharepoint-settings.json`. The local runner uses configured reference-list column display names, but recognises a bounded set of list-source identifiers, check types and action texts. It rejects unsupported active rules rather than interpreting arbitrary instructions. The older `rules_engine.py` remains a separate prototype.

On 4 December, a read-only Graph check confirmed the Main Server, Processing and Processed library URLs and displayed columns. Main Server's `Redaction Processed` (`RedactionProcessed`) is a required Choice field with `Yes`, `No` and `not yet`, default `not yet`, not a Boolean field. Existing items may still be set to No; changing the default does not establish their status. Processing and Processed each have a numeric `Main Server ID` (`MainServerID`) and text `Processing Notes` (`ProcessingNotes`). A working-copy workflow must explicitly populate and verify the numeric source list-item ID; cross-library copying does not establish that mapping automatically. Keep the source site/list and version separately for reliable correlation.

The Microsoft Graph drive-item move request does not move items between drives. Since separate document libraries can be separate drives, validate the chosen cross-library transfer mechanism; if using copy-then-delete for a working copy, verify the destination before any deletion and make retries/reconciliation safe. Never delete or overwrite the original.

The user chose to preserve the original Main Server folder hierarchy in Processing and destination libraries. A disposable file copied from Processing to Processed using the copy helper passed checks for its source version, destination name, parent, size and quickXor hash; both test files were deleted. quickXor is not a cryptographic integrity proof. With explicit user approval, a later live staging test created two disposable Main Server files: one was copied into the same folder structure in Processing with its verified Main Server ID, and the other was stopped in a `Don't Share` folder with source status, notes, date and audit updated. The test files, empty test folders, working copy and disposable audit entries were removed; a read-only preview confirmed no source or working files remained. A separate disposable test verified document and email correlation metadata in two working libraries. Staging does not evaluate content, verify sensitivity labels, route outputs or complete processing; these remain outstanding.

The user requires an audit entry for every document or email examined, including stops. Run references use UK date and minute at run initiation and a per-item sequence, such as `04122026_1301_1`; all entries in that run retain the same prefix. A second run claiming the same minute waits for an available minute. SharePoint enforces unique Run Reference values. The Outcome choices verified on 4 December are Success, Fail, To Be Checked, Stopped and Uncertain. The writer creates a pending record before processing and verifies the final outcome and notes; document notes include the Main Server list-item ID, and email entries retain the message ID. The audit Message ID column is now multiline; a disposable 311-character message ID was written, verified and deleted. Write failures or interrupted requests require reconciliation. Disposable simulated document and email entries were created, verified and deleted; duplicate references were rejected. No actual document or email was processed in those tests. Integration with the future connected workflow remains outstanding. The manual reset does not remove audit records.

The user added the writable Number column `Est Run Cost` and wants a per-run cost view. The current POC records an estimated USD AI-token cost per item: zero when AI is not called, blank if a request's usage is unknown, and a verified estimate from returned input, cached-input and output counts when available. It uses configured UK South regional Standard GPT-4o 2024-11-20 Azure retail rates checked 4 December 2026; those rates and deployment assumptions must be rechecked before use. `run_cost_summary.py` adds recorded amounts for a run prefix and withholds a complete total when entries are pending, unknown or missing. These are AI-only estimates, not the total processing bill: shared compute, storage, licensing and metered label API charges are excluded. A disposable live audit test verified a simulated fractional cost. One live document test left cost unknown and the summary withheld the total; its exact reason was not retained. After the configured response-model name was corrected, another live document test recorded USD $0.0022385 and the one-item summary returned the same total. This is limited verification, not billing reconciliation. The scan is not locked, and email, multi-request accumulation and complete durable restart recovery remain outstanding.

An approved fictional one-document live test initially stopped during the Processing-to-AI queue handoff because the copied working file retained its source correlation. After verified cleanup of the failed pre-AI copies and audit, the code was adjusted to accept an already-matching document ID only on a newly verified cross-library copy, and the same disposable source was retried. It reached AI evaluation and was routed to Uncertain with an unknown AI cost; whether the model returned a response or usage is unverified. The reason was not captured before cleanup. The disposable source, working copies and audit entry were deleted and their absence verified. This was not a completed redaction or release test. A further authorised diagnostic should retain the non-sensitive failure reason and establish whether real usage reaches the cost field.

An additional approved AI-only diagnostic using fictional text and reference names returned model `gpt-4o`, 402 input tokens, zero cached input tokens and 24 output tokens. The cost check rejected that unversioned response because configuration expected `gpt-4o-2024-11-20`. A read-only Azure management check independently confirmed the configured deployment currently uses GPT-4o `2024-11-20`, Standard in UK South, with automatic upgrades disabled. Configuration now matches the reported response name; using the configured rates, the diagnostic estimate is USD $0.00150645. The API response alone cannot verify the deployment version, so recheck version, SKU, region and rates after changes and before relying on estimates. This mismatch may explain the earlier document's unknown cost, but its deleted reason means the cause is not proven. The diagnostic did not write SharePoint.

A separately approved second disposable document test verified a real model-usage estimate of USD $0.0022385 in Redaction Runs, and the one-item run summary matched. The model could not determine the medical-record rule, so the file was routed to To Be Checked rather than released. The test source, working copy and audit were deleted and their absence verified. This does not verify successful redaction, final routing or label preservation.

Audit records now persist a pre-AI/requested/usage-recorded marker and are updated with a conditional SharePoint item version. A fresh process can reattach a pending document audit only when its identity, zero cost and explicit pre-AI marker match; attempted AI requests and older records without a marker are held for manual reconciliation. This does not restore the run's rule snapshot, validate the source or working copies, or provide an automatic restart or processing lock. An approved disposable live audit entry verified pre-AI reattachment, a stale-update rejection and a synthetic cost write; it was deleted and its absence verified.

The audit writer now blocks a new document attempt if the same Main Server ID already has a pending or failed audit, even when no working copy exists. Unidentified pending/failed audit entries and invalid audit outcomes also block processing until investigated. The read-only reconciliation preview reports these audit issues without exposing filenames or notes. The scan is not an atomic claim, does not protect against another machine, and reads the whole audit list on each document attempt; it is not a production-scale or complete recovery mechanism. No automated failed-audit resolution exists yet. Focused mock tests cover detection and a live read-only empty preview verified access; positive live detection has not been tested.

The single-email development runner discovers uncategorised messages recursively, checks folder rules before reading content, verifies message folder and changeKey, stages bounded `.eml` working copies with Source Message ID, evaluates supported MIME and attachments, and records the AI token estimate. Review or uncertain results can be routed to working libraries; original messages are not changed. Exact names in single-part plain-text email bodies can be redacted into a verified new Processing copy; the original queue copy is retained and the audit remains pending for final verification, any required review, label verification and mailbox update. Names in headers or folder paths, signatures, multipart emails, attachments, unsupported encodings and names that cannot be located exactly are held. Redaction has only been tested with mocks and local fictional data, not live, and does not guarantee identification of all names or variants. A pending/failed email audit or existing working copy blocks duplicate processing. The runner cannot yet verify labels, release successes or update mailbox categories; removing a completed review copy separately can allow a retry. The local lock is not distributed. An approved fictional draft without attachments was assessed live: its medical-record determination was uncertain, its copy went to To Be Checked, and the audit recorded estimated AI cost USD $0.0028919. The draft was not sent; the draft, working copy and audit were deleted and their absence verified. Other outcomes and attachments remain mock-tested.

The user created the RedactIT Function App in Demos, UK South, with Linux Python 3.12 and Flex Consumption. A system-assigned managed identity has been enabled. The user explicitly approved matching the existing POC's Graph permissions: Files.ReadWrite.All, Mail.ReadWrite and Sites.Selected are assigned. The first two grant tenant-wide file and mailbox access; configured paths are code controls only. A site-specific grant for Sites.Selected is still needed for non-document lists: an attempted read of site permissions using the current Azure CLI Graph token returned access denied. Managed-identity token acquisition and actual Graph access are not live-tested. The Graph reader supports explicitly selecting managed identity without secret fallback (mock-tested); client-secret authentication remains the default. The Windows local lock is imported only when used and fails closed on other platforms.

The user created a Redaction Initiation list and chose a test run covering eligible documents and emails in the configured locations. A read-only check verified Start Test is a Choice column with Yes, No and In Process and that exactly one control item exists, set to No. `initiation_control.py` conditionally claims Yes-to-In Process and verifies In Process-to-No on batch completion. The new batch runner invokes the existing document and email paths; an infinite Azure Blob lease serializes cooperating cloud runs and is retained after exceptions or interruption for manual reconciliation. The local runners and other applications do not honor this lock. The timer is explicitly disabled by default. Code and package tests use mocks; no timer, batch, cloud lease or managed identity access has been tested live or deployed. A generated deployment folder excludes the local .env and client secret. Azure credentials, site access, a disposable end-to-end test, automatic recovery and final release remain outstanding.

The user also requested a Reset Redaction Process choice control with Yes, In Process and No, and approved the existing full reset scope: delete files in the five working libraries but never Main Server file contents, retain audits, and allow completed emails to be reprocessed. A read-only check found both controls set to No. The source now claims reset under the shared cloud lease, verifies the reset, and records the highest existing audit list item ID in coordination blob metadata before completing the control; older completed email audits no longer block a new attempt, but pending or failed audits still require reconciliation. Both Yes requests are blocked; failures leave the control and lease for investigation. Local runners and other applications do not honor the lease, and must be stopped during reset. Conditional message category PATCH is used; an approved unsent disposable draft test rejected a stale update with HTTP 412 and preserved both test categories. The draft was removed from the test folder and found in Recoverable Items; it was not permanently purged. Microsoft Graph message-update documentation does not explicitly describe If-Match, and the complete reset and cloud boundary remain mock-tested only. The generated deployment folder is stale and must not be used as the current source.

On 4 December 2026 the user reported HTTP 201 when creating a CentralStorage site write grant for the RedactIT managed identity using Graph Explorer. The response and effective access have not been independently verified. An earlier device-code sign-in returned error 530035; its exact blocking policy has not been confirmed. No local installation is required for the Graph Explorer operation.

The fresh `Redact Function\deploy-reset-poc` package contains 30 expected files, matches the current source, excludes `.env`, and uses managed-identity Graph authentication. The earlier `deploy` folder is stale. The package can be deployed with processing disabled for readiness checks, but processing must not be enabled until prerequisites and an approved live test are arranged. The reset, batch, cloud lease and boundary remain mock-tested; the installed local Python lacks the Azure Functions and Azure Blob SDKs, and no packages were installed. A read-only Azure CLI check found no existing deployed functions and no `REDACT_PROCESSING_ENABLED` app setting.

On 4 December 2026 the user deployed the package to RedactIT. Azure reports the app Running and lists `run_test` and `status`; an authenticated call to `/api/status` returned `processing: disabled`. This confirms deployment and the status response, not managed-identity access, AI credentials, cloud locking or a live processing/reset run.

A protected read-only diagnostics endpoint was subsequently added, mock-tested and deployed using Azure remote build. Its initial live response reported managed identity, reads of the configured SharePoint lists, the configured mailbox folder/message-ID query, and Blob account access as OK. The AI API key app setting was initially missing. The endpoint does not test write permissions, Blob lease operations or whether an AI key works. The status endpoint still reports processing disabled. No files or emails were processed or reset.

With the user's explicit approval, the existing local AI key was then configured in RedactIT app settings without displaying its value. Existing settings were checked and preserved, and a fresh diagnostic returned HTTP 200 with all checks OK and the AI credential marked configured. At that point credential validity had not yet been tested. Processing remained disabled after the app restart.

With the user's approval, a single fictional AI connectivity request was made from the deployed Function App. It succeeded using response model `gpt-4o`, with 18 input and 2 output tokens; no documents, emails or reference-list contents were sent. The temporary test endpoint was removed by restoring the prior package, and the app still reports processing disabled. This validates the configured key and basic model access, not redaction quality or end-to-end processing.

The user added `Source Message ID` to all five working libraries to associate email copies with mailbox messages and avoid duplicate unresolved copies independently of retained audit history. Graph verification confirmed each is optional plain multiline text. The app's attempt to create the working-library columns had failed with HTTP 403; no broader site-management permission was granted.

On 4 December 2026 the user started the ten-item fictional test with the timer enabled. The first Word document produced one `Fail` audit entry because the Processing copy did not pass the exact size and quickXor checks; the control remained `In Process`. The batch processes documents before emails and propagates this staging error, so the batch did not complete. The failed audit and copy have not been reconciled, and the cloud lease is designed to remain held after an exception; its current state and whether any execution remains active have not been independently confirmed. Do not retry, reset or break the lease until activity and the exact recovery plan are verified.

A read-only comparison found that the source and copy extracted the same text but differed in size and hash. Within the Office package, the changed parts included SharePoint content-type and library-field XML, a custom-property part, and an additional `[trash]` part; the remaining shared package parts were byte-identical in this example. This is consistent with SharePoint property synchronization, but identical extracted text does not prove complete integrity or safe sharing. Exact-byte comparisons also occur in queueing, evaluation, routing and redaction, so changing only the first check would not fix the pipeline. A SharePoint REST attempt to read parser settings returned HTTP 401; no library settings, files, audits, control values or lease were changed during investigation. A safe verification approach, tests, deployment and explicit reconciliation are still needed.

With the user's approval, the processing gate was temporarily set to false after monitoring showed the initial batch invocation had ended and subsequent timer attempts were failing each minute. A signed-in SharePoint session was then used to create an isolated temporary library and disable its Office property parser. Six fictional source copies (three DOCX, two XLSX and one PDF) passed the existing exact size and quickXor checks, including after writes to test tracking columns; the folder-stopped TXT was not opened. The temporary library was recycled and its absence verified. With separate user approval, `ParserDisabled` was set to true and read back for Processing, Processed, To Be Checked, AI To Review and Uncertain; Main Server was left unchanged. This disables automatic synchronisation between Office document properties and those working-library columns, not RedactIT's explicit SharePoint field writes. This is limited copy testing, not full workflow or label verification. Processing remains paused; the original failed audit, uncorrelated working copy and control state still require a separately agreed reconciliation. The original infinite lease is designed to persist on failure and has not yet been checked or broken.

The user approved reconciliation and removal of the specific failed synthetic copy and lock. A new optional `Reconciliation Status` Choice column was added to Redaction Runs; the local audit guard recognises only the narrowly defined, zero-AI-cost copy-verification failure with a matching reconciliation note and `Staging copy removed` status. Other failed or pending entries still block. After verifying the timer was disabled, the failed audit, source identity and uncorrelated copy, the version-matched failed copy was deleted. The audit remains `Fail` with a reconciliation note and status. An independently verified infinite lease was broken after checking the inventory and audit, and the control returned to `No`; the timer was still disabled at that point. The audit change passed 131 focused document, email, batch and inventory tests, and 12 mocked package/timer tests. A direct Function SDK test could not run because the local interpreter lacks `azure.functions`; no package was installed.

The validated `deploy-reconciled-20261204-v2` package was deployed with Azure CLI remote build; the deployment command reported success. Azure shows the app Running with the timer and both protected HTTP functions discovered. Its status endpoint reported processing disabled before the gate was re-enabled, then enabled; the read-only diagnostics reported identity, SharePoint, mailbox and storage OK and the AI credential configured. These checks do not prove the live batch, redaction or labels. The control was confirmed `No` before re-enabling, and the user will initiate the next test manually. The reconciled code and library configuration have not yet been verified by that end-to-end rerun.

The user initiated the next fictional batch. A read-only check found the control back at `No` and ten new audit entries: eight Uncertain, one Stopped and one To Be Checked. The folder stop, formula workbook hold, PDF hold and unsupported nested-email redaction are consistent with current limitations. All three Word items were held because the conservative redactor rejected non-XML Office package components; a read-only inspection found `[trash]/*.dat` components in their source files. These components must not simply be ignored or retained in a supposedly redacted output without a validated safe approach. Two other items were held because the model returned incomplete person matching. The continuity plan reached a redaction attempt despite no exact configured reference-name match in its extracted text; the prior AI response was not retained, so the cause is unconfirmed. The large proportion of uncertain outcomes is not an acceptable demonstration of reliable classification or completed redaction, even though the holds are safer than false approval. The previous staging failure remains in the audit with its reconciliation status.

Following the user's request to improve the results, Word redaction was updated to remove only unreferenced `[trash]/NNNN.dat` parts from the redacted output while rejecting duplicate entries, encoded or direct references, and other unknown binary components. Originals are unchanged. In-memory tests against two fictional source documents found no identified names in the extracted redacted output; this is not final redaction or label validation. The AI prompt now receives deterministic exact reference-name matches, and the result is held if it omits an exact match or claims a name not found exactly; possible variants remain for review rather than being treated as absent. A three-item fictional model diagnostic produced To Be Checked for all three after the change, but this single sample does not establish accuracy or repeatability. The updated paths passed 110 focused tests and 12 mocked package/timer tests; the new package `deploy-improved-20261204` was deployed by Azure CLI remote build. Health and read-only connectivity checks passed, and the timer was re-enabled and verified. The user intends to reset the completed fictional run; the current nine working/review files will be removed by that reset. The updated workflow still needs a live rerun, and PDF, formula workbooks and nested-email redaction remain unsupported.

The user reported that reset leaves subfolders in the working libraries and asked for only the library roots to remain. The local reset source now inventories working-library subfolders, deletes them deepest-first after deleting their files, checks each folder's identity and emptiness, and requires a final inventory with no working subfolders. Main Server folders and working-library roots remain untouched. This change is not deployed; the user wants to run the existing deployment first. Stop all non-cooperating writers during reset: the Graph emptiness check and folder deletion are separate operations and cannot exclude a concurrent new child. Historical Redaction Runs entries remain intact; pending and failed entries support reconciliation, and completed email entries after the reset boundary support duplicate checks.

The next fictional run recorded five Uncertain, one Stopped, one To Be Checked and three pending document audits. Two pending documents have a redacted Processing copy and an AI queue copy; the third has an AI queue copy. These are not completed outcomes. The user reiterated that labels should be left alone unless required, in which case Public is the development label. The local source now redacts supported XLSX strings across visible and hidden sheets and evaluates bounded direct-range COUNTA and COUNTIF formulas; other formulas and unsupported content remain held. Redacted formula caches are cleared and Excel recalculation requested. In-memory checks against both live fictional workbooks removed the identified names, but did not change SharePoint or prove overall redaction completeness. Review-required redacted DOCX/XLSX outputs now have a locally mock-tested handoff to To Be Checked with verified bytes, working-copy label comparison and explicit source-label review. Successful-candidate finalisation, source-label preservation, required Public assignment and recovery of the current pending audits are still incomplete. None of these changes has been deployed.

The user subsequently deleted the Redaction Runs entries. A read-only check found no audit entries and no working files, with both controls set to No. The seven source documents remained: three marked `not yet` and four marked `No`. Thus a fresh full test would need a reset of source status before initiation; the previous audit history is no longer available for recovery. No reset or deployment was performed by this check.

Check Types the runner understands: `Exact folder-name match`, `Service-list lookup`, `Medical-record check`, `Person-list lookup`. Unsupported active check types or actions stop the run explicitly. Active flags, priorities, supported actions, list entries and folder values are loaded anew for each run; arbitrary new semantics require development.

## 4. Access and security setup (done 3 Dec 2026)

- **Entra app registration "Redact POC"**, single tenant. Tenant ID `af39d455-bfe2-4a3e-9bd5-267e0a12cfaf`, Client ID `7b40531e-459f-46b5-b1f8-d969b35de670`.
- **SharePoint:** `Sites.Selected` (application), with site-specific **read** and **write** grants on CentralStorage. The user created and confirmed the write grant on 4 December 2026. A fresh-token application test created, read and deleted one approved temporary file in Processing. The grant covers the whole site, including Main Server file content, not only its metadata. A prior screenshot showed broader tenant-wide site permissions; inspect configured and effective grants before concluding the app is limited to this site.
- **Mail:** Exchange Online **RBAC for Applications** has `Application Mail.Read` and `Application Mail.ReadWrite` scoped to the intended mailbox; its scope tests returned True for the target and False for another mailbox. Subsequently, the user explicitly chose and consented to Microsoft Graph application `Mail.ReadWrite` in Entra for the whole tenant. This independent grant is additive and gives the app read, update and delete access to every mailbox; the Exchange scope does not restrict it. The reset script's folder and mailbox limits are code controls only.
- **Mailbox write verification:** an initial scoped-role test returned HTTP 403. After the tenant-wide grant, a fresh-token test successfully created an approved disposable draft, removed one category while retaining another, and deleted the draft. The reset script itself has not yet been tested end-to-end against populated live data.
- **Mailbox category:** the user created `Redaction Processed` in the shared mailbox through Outlook on the web on 4 December 2026.
- **File permission:** for the development label API, the user granted Microsoft Graph application `Files.ReadWrite.All`. A fresh token contained this role. It permits file read, update and deletion across the tenant's SharePoint and OneDrive; the site-specific grant and application code do not restrict that permission. With the user's approval, the app was linked to the Azure subscription through `Demos/redact-poc-graph-billing`; a subsequent read showed provisioning succeeded. An approved disposable Word document in Processing received HTTP 202 for Public label assignment, its label ID was verified by extraction, and the test document was deleted. Other formats, existing protected files and automatic downgrade remain untested. Microsoft documents additional protected-API validation and charges per assignment call; managed identities cannot call metered APIs.
- **Sensitivity labels:** the user identified `Public` as the development-document label, with ID `defa4170-0d19-0005-0001-bc88714345d2`, and intends to configure Main Server accordingly. The user subsequently clarified that a label should be applied only when required; otherwise leave it alone. Do not automatically replace labels or assume Public is appropriate for production. A read-only `Get-Label` query returned an empty `LabelActions` collection; this does not establish whether an individual existing file is encrypted. Mandatory-label enforcement, inheritance and preservation through copy and redaction have not yet been verified. Graph's documented application permissions for label assignment and extraction are broader than the existing `Sites.Selected` grant; assignment is also a protected, metered API.
- **Authentication:** client secret read from `Redact POC\.env` (`REDACT_CLIENT_SECRET=...`). `.env` is excluded by `.gitignore`; `.env.example` is the template. Secrets expire: diarise the renewal. For production prefer a managed identity (Function app) or a certificate.
- **Mailbox folder limit:** the intended setting is `Inbox/Redact Emails`; code enforces the selection, not Exchange. The earlier empty-mailbox test ran concurrently with the code change and does not prove that the configured folder was resolved or checked.

### Open security housekeeping
- [x] On 4 December 2026 the user checked both app-registration API permissions and enterprise-app permissions before later consenting to tenant-wide `Mail.ReadWrite`. Exchange role scope tests succeeded for both the intended mailbox and another mailbox, but do not constrain the later Entra grant. Graph Explorer's separate delegated consent should still be reviewed.
- [ ] Revoke Graph Explorer's delegated `Sites.FullControl.All` consent if no longer needed.
- [ ] Never paste secrets or tokens into chat.

## 5. Code (folder `Redact POC`)

| File | What it does |
|---|---|
| `sharepoint-settings.json` | All dynamic config: auth IDs, site URL, list/library URLs and column names, mailbox, mail folder path, email nesting cap (5). No secrets. |
| `sharepoint_reader.py` | Read-only Graph connector. Loads settings and `.env`, signs in as the app, resolves lists from URLs, verifies columns, reads rows. Run `python sharepoint_reader.py` (verified: reads 5 rules). |
| `rules_engine.py` | Prototype decision logic for supplied content facts; does not extract facts, validate all rule configuration or actually redact. `build_lists(reader)` loads reference lists. |
| `extract_content.py` | Local POC extraction for text, Word, Excel, EML and MSG, including supported attachments. Identified incomplete content is held; MSG HTML, workbook formulas, unsupported embedded content and over-depth email are held. Extraction is not proven complete for production. |
| `run_poc.py` | Read-only runner for the local development corpus. Reads live rules/lists once per run, records the snapshot and hash, checks folder stops, extracts eligible content, calls the configured model, and writes a timestamped JSON report. No SharePoint writes or redaction. |
| `audit_log.py` | SharePoint audit writer with conditional updates, limited pre-AI document audit reattachment and a non-atomic guard against new attempts with unresolved document audits. Positive guard cases are mock-tested; complete run recovery and the mailbox processor are not implemented. |
| `estimate_ai_cost.py` and `run_cost_summary.py` | Estimate USD AI token costs using explicitly configured retail rates and summarise known audit values by run prefix. No total is returned for pending, unknown or missing items. Rates can change and other processing costs are excluded; the live audit cost-field write was verified with a simulated value, while model usage and totals remain mock-tested. |
| `connected_sources.py` | Source-discovery helpers enumerate Main Server `not yet` documents and uncategorised messages in the configured folder and descendants; metadata only. Tested with mocks and the empty development sources. Not yet connected to a processing workflow or audit. |
| `working_inventory.py` | Checks working-library schemas and discovers source IDs on existing copies, rejecting missing, invalid or duplicate correlations. Its read-only reconciliation report also lists invalid and duplicate correlations and flags possible pending-redaction pairs without treating them as verified. Tested with mocks and disposable development-library items; not yet integrated with processing. |
| `reconciliation_preview.py` | Read-only diagnostic command for working-copy correlation issues and unresolved document audits. A possible pending-redaction pair is only a hint based on library and note markers, not proof; audit issues are not correlated to verified source versions. It does not lock writers, resume processing or change files. Output contains identifiers and must be protected. An approved disposable live test on 4 December 2026 detected a simulated pending pair and an uncorrelated file; the three test files were deleted and their absence verified. The later audit scan has only been checked live with no issues; positive audit cases remain mock-tested. |
| `copy_working_item.py` | Helpers for folder recreation and asynchronous cross-library copies, with destination and source-version checks. Live-tested with disposable working files; it does not set correlation metadata or verify labels and is not yet integrated. |
| `working_metadata.py` | Writes and verifies exactly one source identifier and notes on a working copy using its list-item version; never writes Main Server. Tested with disposable documents and email-like working items. |
| `stage_documents.py` | Audits source discovery, applies folder stops before copying, conditionally updates stopped source metadata, recreates the source path and stages an eligible copy with source ID. Live-tested using explicitly approved disposable Main Server items. Leaves staged audit entries pending and is not a full processor or command. |
| `queue_ai_document.py` | Prechecks Processing content before AI: unsupported or incomplete content is sent to Uncertain; an exact listed-name match for a configured person-list Stop action records a deterministic stop in Processing, Main Server and the audit. Otherwise, when content rules require assessment, moves the working copy to AI To Review, preserving folder path and source ID. It verifies the destination before deleting the version-matched Processing copy and stops for reconciliation after partial failures. Mock-tested only. |
| `route_held_document.py` | Copies a precheck-held document from Processing to Uncertain, verifies its source ID, notes, folder, hash and version, deletes only the version-matched working copy, then records source status No, notes/date and an Uncertain audit outcome. Partial failures require reconciliation. Mock-tested only. |
| `evaluate_staged_document.py` | Provisional evaluation of an AI-queued document against a validated rule snapshot. Checks source version, working correlation, quickXor and size before downloading, then rechecks versions. Unsupported content and model failures are held as uncertain. Two disposable live tests reached evaluation; the second recorded model usage and an uncertain medical-record determination. |
| `process_ai_document.py` | Evaluates an AI-queued document and routes stops back to Processing, uncertain outcomes to Uncertain, and review outcomes without pending redaction to To Be Checked. It verifies source/copy versions and destination correlation before removing the queue copy, then records No, notes/date and the audit outcome. Supported redactions are prepared in memory and saved as a new pending Processing copy; failed or unsupported redactions go to Uncertain. The caller must pass an explicit label policy or None; unknown requirements, missing required labels and conflicting labels remain pending. Final verification and any required assignment remain outstanding. Disposable live tests routed an uncertain outcome and a review outcome; other outcomes remain mock-tested. |
| `run_document.py` | Preview or, after explicit confirmation, attempt one Main Server document through staging, prechecks and AI evaluation. A local cooperative file lock prevents concurrent runs from the same project path only. Eligible outputs remain pending; label preservation, final success routing, complete recovery, mailbox processing and distributed locking are not implemented. Two disposable live tests exercised Uncertain and To Be Checked routing; not production-ready. |
| `run_email.py` | List or preview eligible messages, or after explicit confirmation stage and assess one email with its supported attachments, audit and estimated AI cost. Redacts exact body names only for single-part plain-text emails, leaving verification pending; no final release, label verification or category update. One approved fictional draft without attachments was assessed live and held for review; redaction and other cases are not live-tested. Not production-ready. |
| `prepare_redacted_document.py` | Prepares UTF-8 TXT and supported DOCX name redactions in memory against a version-checked queue copy, rejects matching names in paths, and re-extracts the output to check identified names. Its bytes are sensitive. Mock-tested only. |
| `save_redacted_document.py` | Creates a separate Processing copy with conflict behaviour `fail`, verifies its correlation and exact downloaded bytes, and retains the original AI-queue working copy. Does not assign labels, update source metadata or finish the audit. Two correlated working copies are intentionally pending; the current inventory rejects duplicates and needs reconciliation support before a complete run. Tenant upload URL compatibility is unverified. Mock-tested only. |
| `sensitivity_label_check.py` | Checks an explicitly required label on a working copy, or makes no label API call when not required or unknown. Missing required labels and conflicts are held; no label is assigned or replaced. Extraction may change working-copy label metadata and invalidate the saved version. Source-label preservation, safe assignment and final verification remain outstanding. Mock-tested only. |
| `reset_poc.py` | Manual development reset: preview by default; `--apply` requires confirmation. The updated local source deletes working-library files and subfolders, resets Main Server metadata and removes the processed category from scoped messages; it never deletes source files or folders. Stop other processing and writers first. Subfolder changes are not deployed or live-verified. |
| `requirements-poc.txt` | Python packages needed by the local content runner. |
| `email_reader.py` | Reads `.eml` and `.msg` with `extract-msg`. Tested on the new synthetic paired messages, not all real-world formats. Follows attached emails to a depth of 5 and flags deeper chains; flag is not integrated into decisions. Ordinary attachments are listed, not inspected. |
| `mailbox_reader.py` | Intended to select `Inbox/Redact Emails` and read MIME without writing. Mailbox connection returned zero messages before the folder-selection change; folder selection and real-message parsing remain unverified. |
| `make_synthetic_corpus.py` | Original synthetic generator. Now refuses to overwrite a non-empty output folder or an existing reference-list file; do not rerun it against the existing corpus. |
| `make_email_scenarios.py` | Creates five new paired, fictional EML/MSG scenarios in a separate folder. Refuses to overwrite that folder. |
| `make_document_scenarios.py` | Creates three fictional Word documents and two Excel workbooks in a separate folder. Refuses to overwrite that folder. |
| `requirements-synthetic.txt` | Dependencies used to generate and verify fictional email, Word and Excel examples; installed locally for the POC. |
| `review_inventory.py` | Earlier offline inventory POC (exact folder-name rules propagate to children). To be superseded by the engine and dry-run. |
| `test_*.py` | 26 focused runner, email, rule and inventory tests passed on 4 Dec. |
| `README.txt` | Offline inventory instructions; local runner instructions are below. |

Test data: `Synthetic Test Data\` contains 11 text files and four `.eml` messages, `Email POC scenarios\` with five paired `.eml`/`.msg` cases, and `Document POC scenarios\` with three `.docx` files and two `.xlsx` files. The staff workbook includes a hidden historical sheet; the review workbook includes formulas. The GP email has a valid `.xlsx` attachment. Selected names and the closed-service folder were updated from the configured SharePoint lists: April Dunning, James Joe, and Archiving and Digital Team.

`Synthetic Test Data\Expected evaluation results.md` records proposed rule outputs and reasoning for each source file. These are expectations, not end-to-end execution results, and rely on the list entries observed on 4 December 2026; update them when approved rules, lists or fixtures change.

On 4 December, seven representative outcomes were checked against the current SharePoint rules and reference lists using manually supplied facts. This verified the decision logic for those inputs, not extraction or analysis of the files.

The current engine was also run on all 30 example paths with live rules and no content facts: four `do_not_share`, 26 `uncertain`. It did not inspect file contents or measure how many items need AI; see the expected-results summary.

### Local read-only runner

From `Redact POC`, run `python -B run_poc.py`. It requires the existing local `.env`, the configured SharePoint access, model key and POC dependencies. It reads the development corpus only and makes billable model requests; do not use it on real data before approvals. Each run writes a new report under `Redact POC\results`; the report contains person names, paths, rule values and reference-list contents and must be protected. It is not a production audit.

The final run on 4 December processed 30 paths: four `do_not_share`, seven `to_be_checked`, one `ready_after_redaction` and 18 `uncertain`; it made 19 model requests. Ten holds arose from incomplete person-match judgements, five from MSG HTML, one from an Excel formula, one from over-depth EML and one from an HTTP 500 model error. The full result and human-readable per-file summary are linked from `Synthetic Test Data\Actual evaluation results - 2026-12-04.md`. Snapshot hash and stored data were verified. An earlier run using the same snapshot produced different results, demonstrating the need to examine repeatability and model reliability.

AI was called for every file reaching the content stage, not only cases proved to need AI. Consequently these numbers cannot establish the minimum AI requirement. A labelled evaluation, stronger extraction coverage, repeatability work and production safeguards are still needed; no result proves a file safe to share.

## 5a. AI staging library

The user created **AI To Review** at https://f6gdcllf0r.sharepoint.com/sites/CentralStorage/AI%20To%20Review. It is configured and used by the deployed fictional-data workflow. Confirm restricted access, retention and information-governance approval before staging real content. A site-wide write grant on CentralStorage is broader than access to this one library, so assess a separate restricted site or more narrowly scoped permissions before granting write access. Alternatively, a queue with controlled storage and pointers may be better at large scale; assess duplication, throughput and cost before choosing.

Proposed flow: folder exclusion and format/size checks first; retain the original untouched; capture a source ID/version/hash and approved rules snapshot; queue only eligible items requiring contextual analysis. Parse email headers, bodies, quoted chains, all nested messages and supported attachments, preserving their provenance and applying depth and size limits. Unknown, encrypted, damaged, unparsed or over-limit content must hold the whole item, not count as clean.

An approved AI service may suggest classifications, names and supporting evidence. Treat document content as untrusted data, not instructions; minimise what is sent, restrict access and logs, specify region/retention, and obtain DPIA and data-sharing approvals. Validate its output against the rules; low confidence, conflicting evidence, incomplete extraction or AI failure goes to human review/uncertain and never automatically shares. Copy and redact only in an isolated output; validate every representation including subject, headers, quoted text and attachments before any authorised release. Retain the GP contact details where policy requires. AI analysis alone is not anonymisation.

Staging needs unique IDs, rule/model version, status and timestamps, deduplication, retry/dead-letter handling, restricted access, an agreed retention/deletion policy and audit trail without sensitive content. Queue events can carry IDs rather than raw documents. `Redaction Processed` remains false until the approved workflow is complete. Do not expand permissions, stage real data or send it to AI until access, retention and approvals are agreed.

## 6. Decisions and agreed behaviour

- Rules-first, AI for contextual judgements. The current local runner calls the model for every eligible file, so it is not yet an optimised rules-first implementation.
- Intended document workflow: preserve Main Server file contents, process a working copy and send verified successful output to Processed. The Function, working-copy operations and metadata writers exist; final successful-candidate routing and verification remain incomplete.
- Apply folder stops and any other applicable deterministic stop checks before copying a file to Processing. Excluded files must not be copied there.
- When a deterministic stop applies, leave the original content untouched and Redaction Processed at No; record the stopping rule and processing date in Main Server's Redaction Notes and Redaction Date. Recording must not require opening the excluded file's content.
- POC reset is a separate, explicitly requested action, not an automatic part of a test run. The manual and cloud reset target all files and subfolders, including those not created by this workflow, in Processing, Processed, To Be Checked, Uncertain and AI To Review; preserve Main Server file contents and folders; reset source tracking fields; and remove only the scoped `Redaction Processed` email category. See the current handover for live verification limits and destructive scope.
- Use a snapshot of the current SharePoint rules for each run; rule changes apply on the next run. Assess how to identify earlier results needing reprocessing when rules change.
- The user identified an existing Azure Foundry deployment for contextual assessment: deployment `gpt-4o` (model `gpt-4o`), resource `brent-0239-devprogram-resource`, region UK South. Its Responses endpoint is `https://brent-0239-devprogram-resource.services.ai.azure.com/openai/v1/responses`. API-key access was verified in the local POC, including one HTTP 500 during the final run. The key must remain local and secret. Production suitability, governance and managed identity remain unverified.
- Every applicable rule is a gate. Folder stop rules are checked first for speed.
- "Don't Share" covers the matched folder and everything beneath it.
- Mostly whole-file/folder exclusion, not black-line redaction (Clive); name redaction only for former residents/staff.
- Email is separate scope: shared mailbox via Graph, plus `.eml`/`.msg`. Embedded emails followed to 5 levels.
- Quotes around names in rule values are for human readability only. Prefer Choice columns over free text.
- Date-based cutoffs are risky (could withhold important old medical records; Jonathan's concern).
- Redacting a name alone may not prevent identification of a person.

## 7. Open questions

- Is COLFP02 the filer in scope? Confirm that numeric Main Server ID means the Main Server library list-item ID and define how the Function updates metadata.
- Agree how to route other failures, retention/access controls for working copies, and behaviour on source or rule changes. Folder stops and other applicable deterministic stops are agreed to run before copying, with the reason and date recorded on the source.
- The reset previews the exact site, libraries and item counts, requires explicit confirmation, reports partial failure and checks its scope afterward. It cannot enforce an exclusive lock with other applications: stop all processing and mailbox edits before applying. Confirm recycle-bin, version-history and retention behaviour and test writes in the development tenant before wider use. A reset of all review libraries also removes pending review files and unrelated files stored there.
- What does "primarily about" mean (a remark, or the whole document)? Current engine: primary only if exactly one listed person appears and they are the main subject; otherwise To Be Checked.
- Final approved business rules; add an Approval Status/version column to the Redaction Rules list.
- Confirm the intended mailbox scope. The current discovery includes `Inbox/Redact Emails` and its subfolders.
- AI/data-protection approvals (DPIA), and which model (Azure OpenAI vs local).
- Proposed filer-to-SharePoint sync tool, direction and status are unconfirmed.

## 8. Status and next steps

See the current handover at the top for verified state and outstanding work.
On resumption, first agree priorities with the user; preserve the current
fictional review copies and audit unless they explicitly approve cleanup.
Prioritise PDF handling, subject to engine/licence selection and safe
verification. Selective AI and a scale design for 500,000 then 3 million files
still need attention. Completion requires reliable final routing, labels,
recovery, security and governance—not just a successful timer run.
