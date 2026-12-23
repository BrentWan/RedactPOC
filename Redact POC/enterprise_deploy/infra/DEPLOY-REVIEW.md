# Enterprise infrastructure - DEPLOY REVIEW (DRAFT, NOT DEPLOYED)

Status: **draft for human review only.** Nothing here has been built, validated, what-if'd or deployed.
`bicep` CLI was **not installed** on the authoring machine, so even an offline `bicep build` was not run.
Written 23 Dec 2026 against Microsoft Learn; API versions (storage 2023-05-01, web 2024-04-01, insights 2020-02-02,
workspaces 2023-09-01, authorization 2022-04-01, diagnosticSettings 2021-05-01-preview, identities 2023-01-31)
were taken from the Learn quickstart "function-app-flex-managed-identities" and the Microsoft.Web/sites reference
(latest is 2025-03-01); none were checked with a compiler.

## Files

- `main.bicep` - resource-group scoped template.
- `main.dev.bicepparam` - placeholders only; copy to a private untracked file and edit.

## What it creates (all new, separate from the existing POC)

| Resource | Notes |
|---|---|
| Enterprise storage account | Table (admission), queue (work), blob container (work). Shared key off, TLS 1.2, no public blob access, OAuth default. |
| Host storage account | Functions host + Flex deployment packages. Separate so host roles never reach the admission table (runbook). |
| 2 user-assigned identities | One per app; their client/principal IDs feed `enterprise_config.template.json`. |
| 2 Flex Consumption plans + 2 Function Apps (Linux, Python) | Coordinator and worker, separate plans so scale limits and cost are independent. |
| Log Analytics workspace + App Insights | Daily cap parameter `dailyCapGb`; App Insights local auth disabled (Entra only). |
| Custom role (table read/add/update, no delete) | Runbook says no built-in role withholds delete. Assignable only in this resource group. |
| Role assignments | See below. |
| Diagnostic settings | Both apps (FunctionAppLogs, AllMetrics); Enterprise table/queue/blob services (read/write/delete logs, Transaction metric; toggle `enableStorageDiagnostics`). |

### Role assignments (least privilege, from the 23 Dec runbook)

| Principal | Scope | Role |
|---|---|---|
| Coordinator MI | admission table | custom Admission Table Writer |
| Worker MI | work queue | Storage Queue Data Reader + Storage Queue Data Message Processor |
| Worker MI | Enterprise table | **none** (deny test required) |
| Both MIs | host storage | Storage Blob Data Owner + Storage Table Data Contributor |
| Both MIs | App Insights | Monitoring Metrics Publisher |

Not in Bicep (manual, tenant-level or other resource): Azure OpenAI role (`Cognitive Services OpenAI User` on the
AI resource), Graph `Sites.Selected` and site grant, Exchange RBAC for Applications, Easy Auth on the coordinator,
operator Reader/monitoring roles, budget and alert rules.

## Hosting plan decision: Flex Consumption (recommended, open for your review)

Sources (learn.microsoft.com, fetched 23 Dec 2026):
- functions-scale: Flex Consumption is the recommended serverless plan for new apps, Linux only (Python runs only on Linux), Premium also GA; function timeout default 30 min, maximum unbounded on both Flex and Premium; 60-min grace period on scale-in for Flex and Premium.
- flex-consumption-plan: per-function scaling (non-HTTP/blob/durable triggers, such as queue triggers, scale on their own instances), instance sizes 512/2048/4096 MB, up to 1,000 instances, VNet integration, always-ready optional, scale to zero.
- functions-premium-plan: always at least one billed instance, minimum monthly cost whether idle or not; suited to continuous/near-continuous workloads and longer runs.
- Runbook section on target-based scaling: queue triggers scale the same way on both plans.

Reasoning: the worker is queue-triggered, bursty and pilot-scale (scale to zero between runs, pay only for execution), and
Flex has full managed-identity host storage support with no Azure Files requirement. Premium is the fallback if
(a) Flex's 60-minute scale-in grace period is too short for a long work item (worker timeouts must be set well under real
processing time; scale-in can interrupt in-flight work, which matters for the safe-recovery design), (b) cold start is
unacceptable, or (c) native dependencies are a problem. **Open:** the existing Function uses `apryse-sdk`, `lxml`,
`Pillow`; Flex is code-only Linux (container support for OS-level dependencies is documented as worker-only preview).
Confirm the wheels work on Linux Python before choosing; if not, change the plan to Premium (EP1) or a container option.
Also confirm Python 3.12 is a supported Flex runtime version (the Learn sample lists 3.10/3.11 only).

## Parameters to fill

| Parameter | Value |
|---|---|
| `namePrefix` | 3-10 lowercase letters/digits; used in names (storage names need to be globally unique; a hash suffix is added) |
| `location` | `uksouth` (default) |
| `dailyCapGb` | Whole GB >= 1, your cost decision |
| `logRetentionDays` | 30-730 |
| `pythonVersion` | Confirm supported on Flex |
| `coordinatorMaxInstances` / `workerMaxInstances` | Scale-out ceiling. The Learn sample used a minimum of 40; if the platform rejects lower values, what-if will say so. Subject to the regional Flex memory quota. |
| `*InstanceMemoryMB` | 512 / 2048 / 4096 |
| `tags` | owner and cost centre placeholders |

Subscription and tenant are chosen by your Azure CLI context, never written to the files. Do not add IDs or secrets to the parameter file.

## Order of operations

1. Pre-deploy checklist (below); confirm you are in the **dev** subscription.
2. Create a new, empty resource group in UK South (do not reuse the POC group).
3. `bicep build` and `bicep lint` (offline) - install Bicep first.
4. What-if; read it line by line (expect only creates).
5. Deploy.
6. Wait up to 30 minutes for role propagation (Tables page) before testing; expect transient 403s.
7. Record the output client/principal IDs into your private copy of `enterprise_config.template.json` and run `enterprise_config_check.py`.
8. Manual steps outside Bicep: Azure OpenAI role, Graph/Exchange scoping, Easy Auth, budget and alerts.
9. Deny tests: worker cannot read/write the admission table; coordinator cannot delete entities; shared key rejected.
10. Deploy code packages only with separate approval (the admission route still returns 503 by design; `ADMISSION_AUTHENTICATION*` is intentionally not set).

## Commands to run MANUALLY (not run by the author)

```powershell
cd "C:\ProCode\Leonard Cheshire\Redact POC\enterprise_deploy\infra"
bicep build main.bicep --stdout > $null     # offline lint/compile
bicep lint main.bicep

az account show                              # confirm dev tenant/subscription first
az group create -n <rg-name> -l uksouth
az deployment group what-if -g <rg-name> -f main.bicep -p <your-private-params>.bicepparam
az deployment group create  -g <rg-name> -f main.bicep -p <your-private-params>.bicepparam -n redact-enterprise-draft
```

Deploying the custom role and role assignments requires Owner or User Access Administrator (or Role Based Access Control Administrator) on the resource group.

## Teardown (manual)

Per runbook order: remove Graph/Exchange grants and consent first (outside Bicep), then:

```powershell
az role assignment list --all --assignee <principal-id> -o table   # review
az group delete -n <rg-name> --no-wait                             # removes everything in the new group
az role definition list --custom-role-only true --query "[?contains(roleName,'Redact Enterprise')]"  # custom role is deleted with the group only if no assignments remain; verify
```

Afterwards: purge nothing is soft-deleted by default for these types except possibly storage blobs/containers (soft-delete
not enabled in this template); confirm the cost report shows no residual resources.

## Estimated cost drivers (no prices given; verify on the Azure pricing pages / calculator)

- Flex Consumption: execution time x instance memory, plus any always-ready instances (none configured); this is the main worker driver, along with `workerMaxInstances` and retries.
- Azure OpenAI / AI calls (outside this template): usually the dominant cost; tokens x retries.
- Log Analytics ingestion (capped by `dailyCapGb`), App Insights data, retention beyond the free period; storage diagnostic logs on every table/queue/blob transaction can be large at 500k files - disable via `enableStorageDiagnostics` if cost grows.
- Storage: transactions (queue/table operations scale with file count), capacity of work blobs, host storage deployment packages.
- Premium (if chosen): minimum one billed instance per plan continuously.
- Egress, Graph/SharePoint licensing, Exchange: outside Azure resource cost; unverified.

## Pre-deploy checklist

- [ ] Written approval for an isolated pilot exists (Project Notes: no deploy without separate approval).
- [ ] Correct dev tenant/subscription selected; new resource group; UK South; no reuse of POC storage or apps.
- [ ] Bicep installed; `bicep build` and `bicep lint` pass with no warnings you cannot explain.
- [ ] What-if shows creates only, no modifies/deletes.
- [ ] Hosting plan decision signed off (Flex vs Premium); Python version and Linux native dependencies confirmed.
- [ ] Runtime region quotas checked (Flex regional memory quota, Log Analytics, storage account count).
- [ ] `dailyCapGb`, retention and max-instance values agreed; budget alert planned.
- [ ] You hold role-assignment rights on the new group; no standing Owner left afterwards.
- [ ] Custom table role DataActions verified in Azure (read/add/update, ETag conditional update) before relying on it; fallback is `Storage Table Data Contributor` at table scope.
- [ ] Confirm Entra-only (no key) access works for Functions host and Flex deployment on both storage accounts.
- [ ] Disposable/fictional data only.

## Open questions / caveats

1. Flex vs Premium suitability for the apryse/lxml/Pillow dependency set and for long-running in-flight work (see above).
2. Python 3.12 support on Flex; Flex `maximumInstanceCount` minimum.
3. Custom role DataAction names and whether `update/action` covers merge/upsert and conditional (ETag) writes; role scope at table level.
4. Both apps share one host storage account with Blob Data Owner (account-wide); split into two accounts if cross-app isolation matters.
5. Public network access is Enabled with default Allow (matches Learn sample); private endpoints/VNet not drafted.
6. Coordinator Easy Auth (Entra) not defined; function-key and `/.auth` interplay unverified.
7. App setting names `EnterpriseStorage__*`, `EnterpriseQueue__*`, `ADMISSION_TABLE_NAME`, `ENTERPRISE_WORK_QUEUE_NAME` are placeholders: the code does not read them yet.
8. Worker blob work-item and enqueue roles (Queue Message Sender, Blob Data roles) are omitted until the queue/blob design is final.
9. Diagnostic log categories for Flex (`FunctionAppLogs`) and storage services were not verified by deployment.
10. Azure Monitor alerting/budget resources not drafted.
