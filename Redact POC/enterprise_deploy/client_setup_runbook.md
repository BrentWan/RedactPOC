# Enterprise client setup checklist and runbook

> **UNVALIDATED DRAFT.** Compiled from reading the local source and notes. Nothing here has been run in
> any Azure, Microsoft 365 or SharePoint tenant. Role names, permission names, commands and licensing
> statements must be verified against current Microsoft documentation and a disposable environment
> before use. Client rollout is **not** a turnkey capability. Do not provision, change cloud settings
> or use live data without separate written approval.
>
> **Documentation review 2026-12-23:** role, permission and hosting statements below were checked against
> current Microsoft Learn pages (reading only; no tenant was touched). Items marked "verified against docs on
> 2026-12-23" were confirmed on the cited page; everything else is still unverified. See "Corrections made"
> and "Still unverified / needs tenant test" at the end.

Use `enterprise_config.template.json` as the single source of client settings and check the filled copy
with `python -B enterprise_config_check.py <private-file>`. The check is offline and structural only.
Keep the filled file and any evidence outside source control. Never copy settings, IDs, URLs, mailbox
addresses or secrets from our environment (`sharepoint-settings.json`, `Project Notes.md`).

## 1. Prerequisites and roles of people

- [ ] Named client owner, security approver, Entra/Global admin, SharePoint admin, Exchange admin, Azure subscription owner.
- [ ] Data-protection review of the scope (residents' and staff data), retention and where processing may occur (region).
- [ ] Written approval reference recorded in `pilot.approval_reference`.
- [ ] Decide pilot (disposable data) vs production; production requires a completed recovery test reference.

## 2. Azure resources (client subscription only)

Separate from any existing deployment; nothing here reuses our environment.

- [ ] Resource group and region (UK region assumed; confirm data-residency needs).
- [ ] **Separate coordinator Function App** and a worker Function App/hosting (design decision retained in notes).
- [ ] **Separate Enterprise storage account** for the admission Table (and queues/blobs as later designed). Do not change the existing Function storage by default.
- [ ] Enterprise account: `AllowSharedKeyAccess=false`, no SAS, public network access reviewed, soft delete/versioning reviewed. Config check enforces `allow_shared_key_access=false`.
- [ ] Azure OpenAI / Foundry resource and a model deployment, in an approved region; confirm pricing basis for cost reporting.
- [ ] Log Analytics workspace and Application Insights for each app; budget and alert rules.

## 3. Identities (managed identities only; no client secrets)

The existing POC uses an Entra app + secret locally, but the deployed Function code requires managed
identity (`auth.method = managed_identity`). Enterprise must not use secrets.

- [ ] Coordinator identity and worker identity are **distinct** principals (the coordinator preview tooling rejects equal object IDs).
- [ ] Record each identity's client ID and principal object ID in the config (four GUIDs).
- [ ] No shared identity with any existing Function App.
- [ ] Review who can assign roles or change identity settings; restrict and audit.
- [ ] Coordinator admission endpoint caller validation: App Service/Functions built-in authentication (Easy Auth) with the Microsoft Entra provider can validate incoming tokens without code. **Verified against docs on 2026-12-23** ([configure Entra authentication](https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-provider-aad)): allowed token audiences; `allowedApplications` (client IDs, 500 characters total); `allowedPrincipals.identities` (object IDs; implies an `oid` claim is required); `WEBSITE_AUTH_AAD_REQUIRE_CLIENT_SERVICE_PRINCIPAL`; `WEBSITE_AUTH_AAD_ALLOWED_TENANTS` (up to 10 tenants, checked against `tid`); and app roles appear in the token `roles` claim. Whether this meets the required boundary for this design (including unauthenticated-request action, the `/.auth` endpoints, and function-key interplay) is **unverified** and needs a tenant test. Use the issuer form `https://login.microsoftonline.com/<tenant-id>/v2.0`, not the legacy `sts.windows.net` form the express setup creates.

## 4. RBAC and permissions (partly verified against docs on 2026-12-23)

| Principal | Resource | Candidate permission | Notes |
|---|---|---|---|
| Coordinator MI | Admission table (Enterprise account) | Narrow custom role: table entity read / add / update. Fallback `Storage Table Data Contributor` | **Verified against docs on 2026-12-23:** built-in `Storage Table Data Contributor` = read/write/delete on table data; `Storage Table Data Reader` = read-only; there is no built-in insert/update-without-delete role, so a custom role is the only way to withhold delete ([Tables Entra auth](https://learn.microsoft.com/en-us/azure/storage/tables/authorize-access-azure-active-directory)). Exact DataAction names for the custom role and ETag/conditional-update behaviour: **unverified**, test in Azure. Scope can be a single table, the account, etc. (narrowest recommended). |
| Worker MI | Admission table | **None** | Design intent. Note Owner/Contributor/Storage Account Contributor give no Entra data access, but any role containing `listKeys/action` can read data via account keys (same page), so confirm Shared Key is disabled and review such roles. Deny tests still required. |
| Worker MI | Work queues (when designed) | Queue trigger: `Storage Queue Data Reader` + `Storage Queue Data Message Processor`. Queue output/enqueue: `Storage Queue Data Contributor` or `Storage Queue Data Message Sender` | **Verified against docs on 2026-12-23** ([Functions connections](https://learn.microsoft.com/en-us/azure/azure-functions/manage-connections?pivots=functions-auth-identity&tabs=host)). Assign at the specific queue where possible (scope-to-queue is supported per the storage REST authorization page). Blob work items: `Storage Blob Data Reader` (input) / `Storage Blob Data Owner` (output, trigger) per the same page; use narrower roles if the design allows. Queue/blob design itself is still pending. |
| Each Function App MI | Host storage (`AzureWebJobsStorage`) | `Storage Blob Data Owner` + `Storage Table Data Contributor` (the latter for diagnostic events) | **Verified against docs on 2026-12-23** (same Functions connections page). Keep this on a host storage account separate from the admission-table account, otherwise the host role would give table write access to the worker. Identity settings: `AzureWebJobsStorage__accountName`, `__credential=managedidentity`, `__clientId` (user-assigned recommended by the page). Consumption/Premium also need Azure Files handling; Flex Consumption has full MI support and no Azure Files requirement. |
| Each app MI | Azure OpenAI | `Cognitive Services OpenAI User` | **Verified against docs on 2026-12-23** for Azure OpenAI resources: allows inference calls with Entra ID, cannot view keys, create/edit deployments or see quota ([Azure OpenAI RBAC](https://learn.microsoft.com/en-us/azure/foundry-classic/openai/how-to/role-based-access-control), "classic" Foundry portal page). Scope to the single resource. Role names for the new Foundry project model (e.g. data-plane role on a Foundry resource/project): **unverified**. |
| Each app MI | Application Insights | `Monitoring Metrics Publisher` + `APPLICATIONINSIGHTS_AUTHENTICATION_STRING` (`Authorization=AAD` or `ClientId=<id>;Authorization=AAD`), and disable local auth on the component | **Verified against docs on 2026-12-23** (Functions connections page). Direct Log Analytics ingestion roles: **unverified**. |
| Key Vault secrets (e.g. Apryse key) | Key Vault | `Key Vault Secrets User` | **Verified against docs on 2026-12-23** (Functions connections page). |
| Operators | Everything | Reader plus separate, time-bound elevation | No standing Owner (Functions page also advises against broad roles such as Owner for app identities). Operator monitoring roles (Monitoring Reader etc.): **unverified**. |

Role assignments can take up to 10 minutes (Functions page) or up to 30 minutes (Tables page) to propagate; expect transient 403s after assigning.

- [ ] Confirm no principal other than intended ones holds data-plane access on the Enterprise account; check inherited and management-plane roles that can re-enable Shared Key or change role assignments.
- [ ] Deny tests: worker cannot read/write the admission table; coordinator cannot delete entities or the table.

## 5. SharePoint

Existing code reads/writes SharePoint through Microsoft Graph app-only, designed around **Sites.Selected**.

- [ ] Client site exists with libraries: Main Server (source), Processing, Processed, To Be Checked, Uncertain (and any rule-selected review libraries, which the code can attempt to create; creation and permissions remain unverified).
- [ ] Lists: Redaction Rules, Redaction Runs, Redaction Initiation, Former/Existing Residents, Former/Existing Staff, Closed/Existing Services. Column display names must match configuration; see `README.txt` for the five required Choice columns on Redaction Rules (no defaults).
- [ ] Grant the Graph application permission **Sites.Selected**, then grant the specific site to the identity with the minimum site role. **Verified against docs on 2026-12-23** ([Selected permissions overview](https://learn.microsoft.com/en-us/graph/permissions-selected-overview); [Create site permission](https://learn.microsoft.com/en-us/graph/api/site-post-permissions?view=graph-rest-1.0)): grant is `POST /sites/{siteId}/permissions` with body `{"roles":["write"],"grantedToIdentities":[{"application":{"id":"<app client id>","displayName":"<name>"}}]}`; the role names are **read, write, owner, fullcontrol** (there is no "manage" role in the docs); the caller needs `Sites.FullControl.All` (a separate, highly privileged admin identity, not the redaction app) and only application permissions can be created this way; the app also needs the Sites.Selected consent in Entra and a token containing it; site-level grants do not break inheritance. Whether `write` suffices for library/list creation and for the exact Graph calls the code makes: **unverified**, test in a disposable site. Verify no tenant-wide Sites.* permission is granted.
- [ ] Mail/Sites permission granting is a tenant admin action: record who approved and when.
- [ ] Inherited access on review libraries must match the To Be Checked template (code checks this; unverified in live tenant).
- [ ] Sensitivity labels: code supports a skip/unsupported label policy; confirm the client's labelling and whether label checks must be enabled (.pptx label checks unsupported).
- [ ] Size/format limits (e.g. 5 MiB file, 20 MiB expanded package) and unsupported formats agreed with the client.

## 6. Shared mailbox

Existing `mailbox_reader.py` is read-only, app-only Graph with `Mail.Read`.

- [ ] Dedicated pilot mailbox and folder path, created by the client.
- [ ] `Mail.Read` is tenant-wide by default for app-only: **restrict to this mailbox only**. **Verified against docs on 2026-12-23** ([RBAC for Applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac)): RBAC for Applications "replaces Application Access Policies", so use it for new setups. Steps: `New-ServicePrincipal` (pointer to the Entra service principal, using the Enterprise Applications object ID, not the app-registration ID), a management scope or administrative unit selecting only the pilot mailbox, `New-ManagementRoleAssignment -App ... -Role <application role> -CustomResourceScope ...`, then `Test-ServicePrincipalAuthorization -Identity ... -Resource <mailbox>`; requires Organization Management (Exchange) and Entra Exchange Administrator to assign. The Exchange grants are independent of Entra grants and the test cmdlet excludes Entra grants. Which application role matches read-only access (e.g. `Application Mail.Read`), whether the unscoped Entra `Mail.Read` consent must be withheld so it does not bypass the scope, and propagation time: **unverified**, test that other mailboxes are denied. Config requires `access_scoped_to_mailbox=true` as an attestation only.
- [ ] Confirm whether message moves/writes are needed beyond read; do not request broader permission than the code needs.

## 7. Licensing and quota (verify)

- [ ] Microsoft 365 / SharePoint / Exchange licences covering the mailbox and site; any Purview or sensitivity-label licensing if labels are used.
- [ ] Apryse licence key (used by the PDF path via `APRYSE_LICENSE_KEY`): confirm the client's own licence terms; store in Key Vault, not config.
- [ ] Azure OpenAI access approval, model availability in region, and TPM/RPM quota sized for the pilot; cost basis confirmed.
- [ ] Function hosting plan limits (current `functionTimeout` is one hour in the existing app; Enterprise needs its own measured design). Facts **verified against docs on 2026-12-23**: Flex Consumption is the recommended serverless plan, Linux only, VNet integration, max 1,000 instances (Consumption 200), instance sizes 512/2,048/4,096 MB, per-function scaling for non-HTTP/blob/durable triggers ([Flex Consumption](https://learn.microsoft.com/en-us/azure/azure-functions/flex-consumption-plan)); Storage Queue triggers use target-based scaling, adding up to four instances at a time, default `extensions.queues.batchSize` 16, and Microsoft recommends one target-based function per app ([target-based scaling](https://learn.microsoft.com/en-us/azure/azure-functions/functions-target-based-scaling)); Premium (EP SKUs) has always-ready instances (max 20 per app), always at least one billed instance, and the same target-based queue scaling ([Premium plan](https://learn.microsoft.com/en-us/azure/azure-functions/functions-premium-plan)). Queue scale targets: up to 2,000 msgs/s per queue, 20,000 msgs/s per account (1 KiB messages), 64 KiB max message ([queue targets](https://learn.microsoft.com/en-us/azure/storage/queues/scalability-targets)). Arithmetic: 500,000 files in 72 h is about 1.9 files/s on average, far below queue limits; the real limits (AI quota, Graph/SharePoint throttling, per-file CPU/time, plan max instances for Premium, Flex per-function max settings, the hour-long timeout) are **unverified** and must be measured.
- [ ] Licensing: no Microsoft documentation was reviewed that establishes licence requirements for Graph Sites.Selected/Mail.Read app-only access or Exchange RBAC for Applications; leave as a client-side licensing check (**unverified**). No prices are stated in this repository; obtain them from the Azure pricing pages at approval time and record page and date.

## 8. Monitoring and cost

- [ ] Application Insights/Log Analytics per app; alerts for failures, poison/dead-letter items, stuck leases, 503/401/403 spikes, quota throttling.
- [ ] Audit evidence retained per policy (no document content in logs; confirm logging redaction).
- [ ] Budget with alert thresholds; tag all resources with `purpose=redact-pilot` and the approval reference.
- [ ] Daily cost review during pilot (AI tokens, storage, hosting, monitoring, retries).

## 9. Recovery

The notes state worker recovery is not yet safe: a lease check, empty queue or missing record does not prove
a worker stopped or a retry is safe, and the Enterprise marker must not be cleared without verified reconciliation.

- [ ] Documented stop procedure (disable processing flag `REDACT_PROCESSING_ENABLED`, stop apps) that is tested.
- [ ] Reconciliation procedure for interrupted claims, duplicates, uncertain acknowledgements and in-flight SharePoint/mailbox writes — design pending.
- [ ] Backup/restore for the admission table and audit data; SharePoint recycle-bin/version restore tested.
- [ ] Evidence of a recovery test recorded in `recovery.recovery_test_reference` (required for production).

## 10. Teardown

- [ ] Stop processing; confirm no in-flight work.
- [ ] Export what the client wants retained (audit, cost evidence) to an agreed location.
- [ ] Remove Graph/Exchange grants first (Sites.Selected site grant removed through the permissions API; the Selected overview page documents `DELETE .../permissions/{id}` for lists, so confirm the site-level equivalent), then role assignments, then Function Apps, storage, AI deployment, monitoring and finally the resource group.
- [ ] Confirm deletion of disposable data in SharePoint including recycle bins, and purge of soft-deleted Azure resources (storage, Cognitive Services names) if names must be reused.
- [ ] Revoke app consent and delete the identities; confirm with a role-assignment and cost report that nothing remains.

## 11. Runbook outline (to be completed after the pilot)

1. Pre-flight: run the config check; verify RBAC and denials; verify site/mailbox grants; fictional data only.
2. Start: Enterprise remains disabled by default; the coordinator admission endpoint currently returns 503 until the ingress, identity and storage boundary are independently validated.
3. Monitor: dashboards and alerts above; stop on any unexpected access denial or cost spike.
4. Recover: only via the verified reconciliation procedure.
5. Close: teardown section, cost report, go/no-go record.

## Known gaps carried from the codebase notes

- Trusted worker authentication and coordinator-only admission are not an enforced boundary yet.
- Worker recovery, distributed run lifecycle, completion verification and retention/cost reporting are incomplete.
- 500,000 files in 72 hours is unproven.
- Live SharePoint library creation, label handling and managed-identity permissions are mock-tested only.

## Corrections made (documentation review, 2026-12-23)

- Sites.Selected roles are **read, write, owner, fullcontrol**; earlier notes mentioning "manage" were wrong. The grant call needs a separate `Sites.FullControl.All` caller. Sources: [overview](https://learn.microsoft.com/en-us/graph/permissions-selected-overview), [site permissions API](https://learn.microsoft.com/en-us/graph/api/site-post-permissions?view=graph-rest-1.0).
- Mailbox scoping: Exchange RBAC for Applications is the current mechanism and replaces Application Access Policies; runbook now names it first. Source: [Exchange RBAC for Applications](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac).
- Table access: built-in Table Data Contributor includes delete; no built-in insert/update-only role exists, so a custom role is required for that restriction. Source: [Tables Entra auth](https://learn.microsoft.com/en-us/azure/storage/tables/authorize-access-azure-active-directory).
- Added missing roles: queue trigger/output roles, host-storage roles (`Storage Blob Data Owner` + `Storage Table Data Contributor`), `Monitoring Metrics Publisher` for App Insights Entra auth, `Key Vault Secrets User`. Source: [Functions connections](https://learn.microsoft.com/en-us/azure/azure-functions/manage-connections?pivots=functions-auth-identity&tabs=host).
- Host storage must be separate from the admission-table account, otherwise the host's Table Data Contributor role gives table write access.
- `Cognitive Services OpenAI User` confirmed for Entra inference calls. Source: [Azure OpenAI RBAC](https://learn.microsoft.com/en-us/azure/foundry-classic/openai/how-to/role-based-access-control).
- Added Easy Auth token-validation options for the admission endpoint. Source: [Entra authentication for App Service/Functions](https://learn.microsoft.com/en-us/azure/app-service/configure-authentication-provider-aad).
- Added Flex Consumption/Premium/queue scaling facts and the 500,000 files / 72 h arithmetic (about 1.9 files/s). Sources: pages cited in section 7.

## Still unverified / needs tenant test

- Exact DataAction names and behaviour of a custom table role (read/add/update, no delete), including conditional (ETag) updates; worker denial including inherited roles.
- Whether Sites.Selected `write` is enough for the library/list creation and operations the code performs; site-level permission deletion call; inherited-permission behaviour on review libraries.
- Exchange application role to use for read-only mail, whether unscoped Entra `Mail.Read` consent bypasses the scope, and denial of other mailboxes.
- Easy Auth as an enforced coordinator boundary (function keys, anonymous paths, `/.auth`), and the repo's "trusted worker authentication" design.
- Foundry (non-classic) data-plane role names for model calls through a Foundry project; Log Analytics and operator monitoring roles; alert/budget permissions.
- Premium maximum instances and per-plan limits, Flex per-function maximum/concurrency settings, queue `batchSize`/`maxDequeueCount`/visibility behaviour with one-hour work items, Graph and SharePoint throttling, Azure OpenAI quota: all needed for the 500,000 files / 72 h goal, which remains unproven.
- Licensing (Microsoft 365/Exchange/Purview/labels, Apryse) and all prices: not reviewed; no prices are quoted here.
- Role propagation delays differ between pages (10 vs 30 minutes); allow for the longer.
